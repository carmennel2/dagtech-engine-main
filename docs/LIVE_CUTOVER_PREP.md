# Day-3 Live Cutover — Bot 1 Only (Arbitrage Engine)

**Audience:** Boss. This is your runbook.  
**Mode:** Advisor — every real-money action below is YOU clicking send. I prepare, monitor, alert.  
**Scope:** Bot 1 (cross-exchange arb) only. Bots 2 & 3 stay in paper for their own multi-day windows.

---

## Pre-flight gate (must be GREEN before flipping)

Do not proceed past this section unless every box is ✅. If any are red, fix before continuing.

| # | Check | How to verify | Owner |
|---|-------|--------------|-------|
| 1 | **Operator key rotated.** Old key (b20697…87216) compromised in commit e152efc. | New key generated, vault re-authorized via AccessGuard, `.env` updated locally only (never committed). | Boss |
| 2 | **AWS CLI configured** for account 525934673282. | `aws sts get-caller-identity` returns the IAM user. Both us-east-1 (engine) and af-south-1 (dapp) reachable. | Boss |
| 3 | **Exchange API keys** in `.env` (NOT committed). Trade permissions enabled, withdrawal disabled. | Bitmart + Coinstore minimum. Read+place-order scopes. Withdrawal whitelist NOT modified at this stage. | Boss |
| 4 | **Bot 1 paper run since refresh** — 24-72 hours, P&L ≥ $0, no circuit trips. | Tail engine logs; check `paper_gate.passed=True` in DB. | Me + Boss |
| 5 | **Capital staged** at the right exchanges. | Bitmart: ~$2,500 USDT + ~5M BDAG. Coinstore: ~$2,500 USDT + ~5M BDAG. (Splits per `venues.yaml` `max_position_usd: 5500`.) | Boss |
| 6 | **Withdrawal whitelist** on each exchange includes ONLY a single Boss-controlled cold address. | Manual on each exchange UI. NEVER add hot addresses. | Boss |
| 7 | **Daily-loss limit ($300)** and consecutive-loss limit (5) confirmed in `config/thresholds.yaml`. | Cat the file; verify floors. | Me |
| 8 | **KILLSWITCH plan rehearsed** (one-line PowerShell). | Run dry: `docker exec dagtech-engine touch /app/runtime/KILLSWITCH` then verify next scan halts. | Me |
| 9 | **Vault solvency** verified. | `eth_call` to `currentEpoch()`, `totalSupply()`, `highWaterMark()`; sanity-check vs expectation. | Me |
| 10 | **Rollback procedure** tested on the test-deposit. | Withdraw the tiny existing test deposit through the queued-withdrawal flow once, then redeposit. Confirm round-trip works. | Boss |

---

## Capital movement plan — 1M BDAG → Live

Boss says "use 1mil blockdag from my wallet". Treat the 1M BDAG as the live tier, not all of it deployed at once.

### Phase A — Custody pre-stage (before Day 3, Boss-only actions)

1. **Generate a fresh hot wallet** for the engine to sign exchange withdrawals from later. Keep its private key in `.env` ONLY. Add to vault AccessGuard if needed.
2. **Send 100k BDAG → Bitmart deposit address** (10% allocation). Wait for confirmations. Verify balance shows in Bitmart UI.
3. **Send 100k BDAG → Coinstore deposit address** (10% allocation). Same.
4. **Sell 200k BDAG for USDT** at market on Bitmart and Coinstore (split 50/50). Target: ~$2.5k USDT each at current BDAG price (~$0.000237 per the thresholds doc; if price has moved, re-quote first). This balances capital so the arb engine has both legs.
5. **Hold remaining 800k BDAG** in cold storage / Boss's Trezor / Ledger. The engine never touches it. We can promote more later if Bot 1 proves stable.

> Why not deploy all 1M? Because the venue caps (`max_position_usd: 5500`) and `max_trade_usd: 100` mean the engine literally cannot use more than ~$11k of working capital across both venues at once. Stuffing extra BDAG into hot exchange wallets is just liquidity risk.

### Phase B — Vault deposit (optional, only if you want followers to copy)

Skip this for Day 3 if you're just verifying the engine. Re-visit after Bot 1 has 7 days of live PnL.

If you DO want the StrategyVault to receive a deposit on Day 3 to mark the live era:
1. Approve USDT for the vault contract from your address.
2. Call `deposit(amount, receiver=your_address)`.
3. Wait for `Deposited` event.
4. Confirm shares minted at `INITIAL_SHARE_PRICE` (1 share = 1 USDT).

The settlement worker will then automatically settle epochs every `EPOCH_INTERVAL` (12h default), updating NAV based on engine PnL.

---

## Live-mode flip (the actual cutover)

Once the gate is fully green, the flip is **two file edits and one restart**. The README's double-gate keeps it from being a single-keystroke mistake.

### Step 1 — Edit `.env` on the host (not committed)

```bash
# /opt/dagtech-engine/.env  (or wherever you run docker compose)
DRY_RUN=false
PAPER_MODE=false
BITMART_API_KEY=<from your password manager>
BITMART_API_SECRET=<...>
BITMART_API_MEMO=<...>
COINSTORE_API_KEY=<...>
COINSTORE_API_SECRET=<...>
OPERATOR_PRIVATE_KEY=<NEW key, post-rotation>
VAULT_ADDRESS=0xe3ea19cC83138B15448E5074AdA5da98A5622dFa  # confirmed live, epoch 3
BLOCKDAG_CHAIN_ID=1043     # testnet — flip to 1404 only after a full 7-day live shakedown on testnet vault
```

### Step 2 — Edit `config/venues.yaml`

```yaml
venues:
  bitmart:
    enabled: true
    execute: true   # ← was false
    # ...
  coinstore:
    enabled: true
    execute: true   # ← was false
    # ...
```

Leave lbank/pionex/mexc/xt at `enabled: false` (per current config; they're problematic).

### Step 3 — Restart engine

If running locally:
```powershell
cd C:\Users\Dawie\Documents\BDAG-Project\engine-prod
docker compose down
docker compose up -d --build
docker compose logs -f dagtech
```

If running on AWS ECS (preferred for live):
```powershell
.\scripts\deploy-aws.sh   # builds + pushes to ECR + force-new-deployment
```

### Step 4 — Watch the first hour

Engine logs should show, in order:
1. `Loaded 2 exchange configurations`
2. `bitmart connected`, `coinstore connected`
3. `Active exchanges: ['bitmart', 'coinstore']`
4. `Arb engine configured (paper-proven: 208 trades, $690 PnL)`
5. `Boot complete. 1/3 engines active.` (Bot 1 only — Copy/Auto disabled per Phase 1)
6. Real trade signals: `[ARB] sig_xxxx: bitmart→coinstore 100.0000 BDAG @ buy=$0.000237 sell=$0.000241 P&L=$0.42`

Within 60 minutes you should see at least 2-3 fills (cross-venue spread on BDAG/USDT typically opens once every 10-30 min at current liquidity). If after 90 min you've seen ZERO fills, stop and investigate — circuits may have tripped.

### Disable Copy + Auto explicitly for Day 3

Add to `.env`:
```
COPY_ENGINE_ENABLED=false
AUTO_ENGINE_ENABLED=false
```

These come back online only after their own paper windows (see PAPER_WINDOWS.md when I write it).

---

## Hot kill switches

Three independent ways to halt instantly. Memorize.

| # | What | When |
|---|------|------|
| 1 | `docker exec dagtech-engine touch /app/runtime/KILLSWITCH` | Engine sees this on next scan, no new trades, finishes any in-flight order. Reversible: `docker exec dagtech-engine rm /app/runtime/KILLSWITCH`. |
| 2 | `docker compose down` | Stops the container. New trades impossible. In-flight orders may complete on the exchange side. Reversible: `docker compose up -d`. |
| 3 | Exchange-side: pull API keys via UI | Nuclear option. Anything in-flight on the exchange will fail to settle. Use only if you suspect key compromise or runaway behavior. |

**Built-in circuit breakers** (no Boss action required, fire automatically):
- Daily loss > $300 → engine halts trading until next day.
- 5 consecutive losing trades → engine halts pending manual review.
- Venue divergence > 2000 bps (20%) → engine halts (suggests pricing manipulation or one venue is broken).
- Fewer than 2 venues online → engine halts (no arb possible with 1 venue).

---

## Monitoring during the live window

I'll set this up so each is a one-click view for you:

1. **PROGRESS.md** — auto-updated daily by `bdag-engine-health` scheduled task with overnight stats.
2. **Cowork artifact (live)** — once Bot 1 is live I'll build an artifact that calls the Settlement API every 30s for current NAV, today's PnL, trade count, win rate. Refreshes when you open the page.
3. **Windows toast** — `bdag-engine-health` already wired to dispatch on material state changes (engine down, KILLSWITCH set, daily loss circuit fired, AWS service flapping).
4. **bdagscan link** — `https://bdagscan.com/address/0xe3ea19cC83138B15448E5074AdA5da98A5622dFa` shows vault state on-chain.

---

## Rollback (if Day 3 goes sideways)

If anything alarms you in the first hour:

1. **Halt** with kill switch #1 above.
2. **Snapshot** the DB: `docker cp dagtech-engine:/app/data/bdag_arb.db ./incident-$(Get-Date -Format yyyyMMdd-HHmm).db`
3. **Pull keys** from `.env` (move them to a backup file outside the repo). Set `BITMART_API_KEY=` etc. to empty.
4. **Revert** `config/venues.yaml`: set `execute: false` on both venues.
5. **Set** `DRY_RUN=true` in `.env`.
6. **Restart**: `docker compose up -d`. Engine boots back into paper mode, no real-money risk.
7. **Withdraw** any USDT/BDAG sitting in exchange hot wallets back to your cold address. Don't leave them sitting there if you're not actively trading.
8. **Ping me** so I can review logs and produce a post-mortem.

---

## What I will NOT do, ever, even if asked

- Submit transactions to the StrategyVault on your behalf.
- Move funds between wallets.
- Place real orders on Bitmart, Coinstore, or any exchange.
- Add API keys to a config file you've staged for commit.
- Flip `execute: true` on a venue without your written go-ahead in chat.
- Remove the KILLSWITCH while you're offline if you set it.

I will: prepare every file, draft every command, watch every log, dispatch every alarm.

---

*Doc generated 2026-05-09 by Claude during Boss's away window.*
