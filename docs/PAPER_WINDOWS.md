# Paper-Trading Windows for Bots 2 & 3

**Why this doc exists:** Bot 1 (arb) has 24h paper history at +$682.71 / 207 fills. Bots 2 (copy) and 3 (auto) have **zero** paper-trade hours. Putting real money on either is a coin flip until each has its own track record.

This is the plan to get them ready, in parallel to Bot 1 going live.

---

## Bot 2 — Copy Trade Engine

**What it does:** Polls the BingX leaderboard every 5s, picks the top N traders by ROI/win-rate/drawdown, mirrors their open/close on whichever exchanges in our pool can fill.

**Strategy risk profile:** *medium-high.* You're inheriting someone else's risk. A leader who's been hot for 30 days can still rug their followers in one bad weekend. Mitigations are baked in (`max_drawdown_pct=30`, `min_win_rate_pct=55`, `min_trades=20` filter on leader pool), but the strategy is fundamentally trust-the-leader.

**Configuration (orchestrator defaults):**
- `LEADER_TOP_N=50`, `LEADER_MIN_ROI=10`, `LEADER_MIN_WIN_RATE=55`, `LEADER_MIN_TRADES=20`, `LEADER_MAX_DD=30`
- Per-position cap: `COPY_MAX_POS=500` USDT, leverage cap 5x, max 5 leaders followed simultaneously
- Refresh leaderboard every 5 min, scan every 5s

### Recommended paper window

| Day | Mode | Capital | What we look at |
|-----|------|---------|----------------|
| 1-3 | Paper, leaders mirrored, no settlement | 0 real $ | Does it identify leaders? Does it fire signals? Are signals sensible (size, side, symbol)? |
| 4-7 | Paper, with synthetic $5k leader-mirror book | 0 real $ | Cumulative P&L. Drawdown profile per leader. Time-to-detect when a leader goes south. |
| 8-14 | Paper, full leader pool, $25k synthetic book | 0 real $ | Final go/no-go decision. Min bar to live: positive P&L over 7 consecutive days, no single-day drawdown > 8%, no single leader contributed >50% of P&L. |
| 15+ | Live with $1k real capital, $200 per-leader cap | $1k | Live shakedown. If clean for another 7 days, ramp 5x. |

### Critical pre-launch checks

- [ ] BingX leaderboard scraping isn't breaking (CAPTCHAs, rate limits, layout changes). The `leader_discovery.py` module hasn't run since written — needs a smoke test.
- [ ] Margin/leverage settings on connected exchanges match what the leader is using on BingX. Mirroring a 10x BingX leader at 1x our exchange = different P&L curves.
- [ ] Symbol mapping verified: many BingX leader trades will be perpetuals; our spot exchanges may not support the same instruments. We need to skip non-mirrorable trades cleanly.

---

## Bot 3 — Auto Trade Engine

**What it does:** Pulls the top 10 cryptos by 24h volume, watches 5-minute candles, fires when RSI(14) is oversold + EMA(9) crosses above EMA(21) + last candle has volume-spike (>1.5x avg). Position size $100. Stop-loss 2%, take-profit 4%.

**Strategy risk profile:** *medium.* Classic momentum entry, conservative R:R 1:2. The risk is whipsaw: in a chop market, RSI+EMA crossover fires constantly and you bleed on stops.

**Configuration (orchestrator defaults):**
- `AUTO_TOP_PAIRS=10`, `AUTO_TIMEFRAME=5m`, `AUTO_RSI_PERIOD=14`, `AUTO_EMA_FAST=9`, `AUTO_EMA_SLOW=21`
- Per-position: `AUTO_POS_SIZE=100` USDT, max 5 concurrent
- Risk: `AUTO_STOP_LOSS=2.0%`, `AUTO_TAKE_PROFIT=4.0%`
- Scan every 30s

### Recommended paper window

| Day | Mode | Capital | What we look at |
|-----|------|---------|----------------|
| 1-3 | Paper, full pair pool | 0 real $ | Signal frequency (expect 2-10/day). Hit ratio. Win rate. |
| 4-7 | Paper, $500 synthetic | 0 real $ | Realised P&L. Worst drawdown. Avg trade duration. Hit-rate by symbol — some pairs may be much better than others. |
| 8-14 | Paper, $5k synthetic, full 5-position book | 0 real $ | Final go/no-go. Min bar to live: win rate ≥ 45%, profit factor ≥ 1.5, no single-day drawdown > 5%, no consecutive losing day count > 4. |
| 15+ | Live with $500 real capital, $100 max position | $500 | Live shakedown. If clean for 7 days, ramp 4x to $2k. |

### Critical pre-launch checks

- [ ] Top-10 pair selection works (if it accidentally drops to USDC stables / wrapped tokens / leveraged tokens, the strategy misfires).
- [ ] Stops execute reliably across exchanges — many spot venues don't have native stop orders, so we may need engine-side stop simulation. Confirm the auto_engine.py code handles this.
- [ ] No conflict with Bot 1 (arb): if both want to use the same exchange, the orchestrator must serialize order placement to avoid balance contention.

---

## Combined live-progression timeline

Reading left-to-right, conservative:

```
Day 0 (today, 2026-05-09)  ──── KILLSWITCH set, all engines parked.
Day 1                       ──── Boss back, AWS + keys configured. Engine starts in paper mode (3 engines, all synthetic).
Day 1-3                     ──── Bot 1 paper run (refresh validation). Bots 2/3 also paper in parallel (data gathering only).
Day 3                       ──── Bot 1 LIVE per LIVE_CUTOVER_PREP.md (with $5.5k working capital from 1M BDAG allocation).
Day 4-7                     ──── Bot 1 live shakedown. Bots 2/3 still paper.
Day 8-14                    ──── Bots 2/3 hit Day-7 paper checkpoint. Decide go/no-go for live.
Day 15-21                   ──── Whichever of 2/3 passed → small live ($500-$1k). Other stays paper or retires.
Day 22+                     ──── Ramp survivors. Re-evaluate strategies with another web3-best-practices review at the 30-day mark.
```

This timeline assumes nothing breaks. Real life adds slack. Every Day-N gate must pass before the next phase.

---

## What I'd recommend Boss decide upfront

1. **Capital ceiling per bot.** Right now there's no cap on Bots 2 & 3. Cap each at ≤25% of total live AUM until they've earned more.
2. **Drawdown halt.** If any bot's 30-day drawdown exceeds 15%, pause it pending review. This is in addition to the per-trade circuit breakers already in code.
3. **Anti-correlation check.** If Bots 1 and 2 both want to long BDAG at the same moment, that's not diversification — that's concentrated risk. Add a top-level orchestrator rule: max 60% of AUM exposed to any single asset across all bots.
4. **Strategy review cadence.** Schedule a 30-day strategy retrospective in the calendar (I can set it as a recurring task). Markets change; what worked in April 2026 may not work in May.

---

*Doc generated 2026-05-09 by Claude during Boss's away window.*
