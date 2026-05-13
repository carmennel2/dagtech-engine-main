"""Smoke test — verifies all DAG Evolution modules work end-to-end.

Tests:
  1. Bot registration across all tiers
  2. Cap enforcement (under cap, at cap, over cap)
  3. Bot allocation (proportional split)
  4. Settlement event building + Merkle root
  5. Outbox enqueue + drain
  6. Lifespan retirement
  7. Copy engine signal propagation
"""
import sqlite3
import json
import sys
import os
from decimal import Decimal

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bdag_arb.evolution.bot_registry import (
    BotRegistry, BotType, BotTier, BotStatus, TIER_CONFIGS, ZERO
)
from bdag_arb.evolution.cap_enforcer import CapEnforcer, CappedResult
from bdag_arb.evolution.settlement import (
    SettlementBuilder, SettlementEvent, TradeDigest,
    build_merkle_root, keccak256, to_usdt_e6
)
from bdag_arb.evolution.outbox import SettlementOutbox
from bdag_arb.evolution.bot_allocator import BotAllocator, AllocationResult
from bdag_arb.evolution.copy_engine import CopyEngine, CopySignal

PASS = 0
FAIL = 0

def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} — {detail}")


def main():
    global PASS, FAIL
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA journal_mode=WAL")

    # ── 1. Bot Registry ──────────────────────────────────────────
    print("\n1. Bot Registry")
    reg = BotRegistry(conn)

    bot1 = reg.register_bot("0xAlice", BotType.ARBITRAGE, BotTier.CORE, loaded_usd=Decimal("202"))
    check("Core arb registered", bot1.status == BotStatus.ACTIVE)
    check("Correct max_load", bot1.tier_config.max_load_usd == Decimal("202"))
    check("Daily cap = $2.02", bot1.daily_cap_usd == Decimal("2.02"))

    bot2 = reg.register_bot("0xBob", BotType.ARBITRAGE, BotTier.KERNEL, loaded_usd=Decimal("1010"))
    check("Kernel arb registered", bot2.bot_tier == BotTier.KERNEL)

    bot3 = reg.register_bot("0xCarol", BotType.COPY, BotTier.ENGINE, loaded_usd=Decimal("5050"))
    check("Engine copy registered", bot3.bot_type == BotType.COPY)

    active = reg.get_active_bots()
    check("3 active bots", len(active) == 3)

    arb_bots = reg.get_active_bots(bot_type=BotType.ARBITRAGE)
    check("2 arb bots", len(arb_bots) == 2)

    # ── 2. Cap Enforcer ──────────────────────────────────────────
    print("\n2. Cap Enforcer")
    cap = CapEnforcer(reg)

    # Under cap
    r = cap.apply_cap(bot1, Decimal("1.50"))
    check("Under cap: capped=$1.50", r.capped_pnl_usd == Decimal("1.50"))
    check("Under cap: surplus=$0", r.surplus_usd == ZERO)
    check("Under cap: not capped", r.is_capped == False)

    # Hit cap (remaining = 2.02 - 1.50 = 0.52)
    r2 = cap.apply_cap(bot1, Decimal("1.00"))
    check("Over cap: capped=$0.52", r2.capped_pnl_usd == Decimal("0.52"))
    check("Over cap: surplus=$0.48", r2.surplus_usd == Decimal("0.48"))
    check("Over cap: is_capped=True", r2.is_capped == True)

    # Already at cap
    r3 = cap.apply_cap(bot1, Decimal("5.00"))
    check("At cap: capped=$0", r3.capped_pnl_usd == ZERO)
    check("At cap: surplus=$5.00", r3.surplus_usd == Decimal("5.00"))

    # Losses pass through
    r_loss = cap.apply_cap(bot2, Decimal("-2.50"))
    check("Loss passes through", r_loss.capped_pnl_usd == Decimal("-2.50"))
    check("Loss: no surplus", r_loss.surplus_usd == ZERO)

    # ── 3. Merkle Tree + Settlement ──────────────────────────────
    print("\n3. Settlement Builder")
    builder = SettlementBuilder("0xSigner", private_key="test-key")

    trades = [
        TradeDigest("sig1", 1000, "XT", "CoinEx", 100.0, 3.50),
        TradeDigest("sig2", 2000, "XT", "LBank", 200.0, 2.10),
        TradeDigest("sig3", 3000, "CoinEx", "LBank", 150.0, 1.80),
    ]

    leaves = [t.to_leaf() for t in trades]
    root = build_merkle_root(leaves)
    check("Merkle root is 32 bytes", len(root) == 32)
    check("Merkle root not empty", root != b"\x00" * 32)

    # Single leaf
    single_root = build_merkle_root([leaves[0]])
    check("Single leaf = leaf itself", single_root == leaves[0])

    # Empty
    empty_root = build_merkle_root([])
    check("Empty root = 32 zero bytes", empty_root == b"\x00" * 32)

    # Build event
    event = builder.build_event(
        bot=bot1,
        period_start=1000,
        period_end=2000,
        trades=trades,
        gross_pnl_usd=Decimal("7.40"),
        capped_pnl_usd=Decimal("2.02"),
        surplus_usd=Decimal("5.38"),
        yield_bps_earned=100,
    )
    check("Event has event_id", event.event_id.startswith("0x"))
    check("Event has bot_id", event.bot_id == bot1.bot_id)
    check("Event has signature", event.signature.startswith("0x"))
    check("Event capped revenue", event.capped_revenue_usdt_e6 == 2020000)
    check("Event surplus", event.surplus_above_cap_usdt_e6 == 5380000)
    check("Event merkle root", event.trades_merkle_root.startswith("0x"))
    check("Event trades count", event.trades_count == 3)

    # to_dict / to_json
    d = event.to_dict()
    check("to_dict has eventId", "eventId" in d)
    j = event.to_json()
    check("to_json is valid JSON", json.loads(j) is not None)

    # USDT conversion
    check("$2.02 → 2020000", to_usdt_e6(Decimal("2.02")) == 2020000)
    check("$0.00 → 0", to_usdt_e6(Decimal("0")) == 0)

    # ── 4. Outbox ────────────────────────────────────────────────
    print("\n4. Outbox")
    delivered = []
    def mock_deliver(payload):
        delivered.append(payload)
        return True

    ob = SettlementOutbox(conn, delivery_fn=mock_deliver)
    oid = ob.enqueue(event)
    check("Enqueued (id > 0)", oid > 0)

    # Idempotent
    oid2 = ob.enqueue(event)
    check("Idempotent re-enqueue", oid2 == oid)

    # Drain
    result = ob.drain()
    check("Drain delivered 1", result["delivered"] == 1)
    check("Delivery fn called", len(delivered) == 1)
    check("Payload matches", delivered[0]["eventId"] == event.event_id)

    # Stats
    stats = ob.get_stats()
    check("Stats show delivered", stats["counts"].get("delivered", 0) == 1)
    check("Circuit closed", stats["circuit_state"] == "closed")

    # ── 5. Bot Allocator ─────────────────────────────────────────
    print("\n5. Bot Allocator")
    # Reset cap enforcer for clean test
    cap2 = CapEnforcer(reg)
    alloc = BotAllocator(reg, cap2)

    result = alloc.allocate_trade(
        signal_id="test-alloc-1",
        ts_ms=5000,
        bot_type=BotType.ARBITRAGE,
        symbol="BDAG/USDT",
        buy_venue="XT",
        sell_venue="CoinEx",
        buy_price=0.001234,
        sell_price=0.001256,
        size_usd=500.0,
        gross_pnl_usd=8.90,
    )

    check("Allocated to 2 arb bots", len(result.bot_allocations) == 2)
    total_share = sum(a.share_pct for a in result.bot_allocations)
    check("Shares sum to 100%", abs(total_share - Decimal("1")) < Decimal("0.0001"))

    # Check proportionality: bot1=202, bot2=1010, total=1212
    # bot1 share = 202/1212 ≈ 16.67%, bot2 share = 1010/1212 ≈ 83.33%
    for a in result.bot_allocations:
        if a.bot.bot_id == bot1.bot_id:
            check("Core bot ~16.7% share", abs(float(a.share_pct) - 0.1667) < 0.01,
                  f"got {float(a.share_pct):.4f}")
        elif a.bot.bot_id == bot2.bot_id:
            check("Kernel bot ~83.3% share", abs(float(a.share_pct) - 0.8333) < 0.01,
                  f"got {float(a.share_pct):.4f}")

    # ── 6. Copy Engine ───────────────────────────────────────────
    print("\n6. Copy Engine")
    cap3 = CapEnforcer(reg)
    alloc3 = BotAllocator(reg, cap3)
    copy_eng = CopyEngine(alloc3)

    copy_results = []
    copy_eng.set_on_allocated(lambda r: copy_results.append(r))

    signal = CopySignal(
        signal_id="arb-123",
        ts_ms=int(__import__("time").time() * 1000),
        symbol="BDAG/USDT",
        buy_venue="XT",
        sell_venue="LBank",
        buy_price=0.001234,
        sell_price=0.001256,
        size_usd=500.0,
        gross_pnl_usd=8.90,
    )

    # Process directly (without worker thread for deterministic test)
    copy_eng._process_signal(signal)
    check("Copy allocated to 1 copy bot", len(copy_results) == 1)
    check("Copy signal processed", copy_results[0].signal_id == "COPY_arb-123")

    stats = copy_eng.get_stats()
    check("Copy stats: 1 processed", stats["signals_processed"] == 1)

    # ── 7. Lifespan Check ────────────────────────────────────────
    print("\n7. Lifespan Check")
    should_retire = cap.check_lifespan(bot1, 3_650_000)
    check("365% yield → retire Core bot", should_retire == True)

    should_not = cap.check_lifespan(bot1, 100)
    check("Small yield → don't retire", should_not == False)

    # ── Summary ──────────────────────────────────────────────────
    print(f"\n{'='*50}")
    print(f"Results: {PASS} passed, {FAIL} failed out of {PASS + FAIL}")
    print(f"{'='*50}")

    return FAIL == 0


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
