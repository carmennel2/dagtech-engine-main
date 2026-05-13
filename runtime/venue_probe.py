"""Probe every candidate exchange for a live BDAG/USDT orderbook.
Tests both ccxt-supported and direct-REST venues in parallel.
Outputs a JSON summary of which venues respond with valid books.
"""
import asyncio, json, time, traceback
import ccxt.async_support as ccxt_async
import aiohttp

# ccxt exchanges to probe — spans everything known to list microcaps
CCXT_CANDIDATES = [
    "mexc", "gate", "kucoin", "bitget", "bingx", "htx", "bybit", "okx",
    "phemex", "digifinex", "poloniex", "probit", "latoken", "xt",
    "bitmart", "lbank", "coinex", "hitbtc", "bitfinex", "bitstamp",
    "bitrue", "tidex", "whitebit", "toobit", "cryptocom",
]

# Direct REST probes for venues ccxt doesn't support or fails on
REST_CANDIDATES = {
    "coinstore":  ("https://api.coinstore.com/api/v1/market/depth/BDAGUSDT", "coinstore"),
    "pionex_us":  ("https://api.pionex.us/api/v1/market/depth?symbol=BDAG_USDT&limit=5", "pionex"),
    "pionex_com": ("https://api.pionex.com/api/v1/market/depth?symbol=BDAG_USDT&limit=5", "pionex"),
    "biconomy":   ("https://www.biconomy.com/api/v1/depth?symbol=BDAG_USDT", "biconomy"),
    "weex":       ("https://api.weex.com/v1/market/depth?symbol=BDAGUSDT&type=step0", "weex"),
    "p2b":        ("https://api.p2pb2b.com/api/v2/public/depth/result?market=BDAG_USDT&limit=5", "p2b"),
    "btse":       ("https://api.btse.com/spot/api/v3.2/orderbook/L2?symbol=BDAG-USDT&depth=5", "btse"),
    "bitmart2":   ("https://api-cloud.bitmart.com/spot/quotation/v3/books?symbol=BDAG_USDT&limit=5", "bitmart"),
    "lbank2":     ("https://api.lbkex.com/v2/depth.do?symbol=bdag_usdt&size=5", "lbank"),
    "toobit2":    ("https://api.toobit.com/quote/v1/depth?symbol=BDAGUSDT&limit=5", "binance"),
    "bitrue2":    ("https://openapi.bitrue.com/api/v1/depth?symbol=BDAGUSDT&limit=5", "binance"),
}

HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

async def probe_ccxt(exchange_id):
    result = {"id": exchange_id, "ok": False, "error": None, "bid": None, "ask": None, "gross_spread_bp": None, "venue_ts_ms": None}
    try:
        cls = getattr(ccxt_async, exchange_id, None)
        if cls is None:
            result["error"] = "ccxt class missing"
            return result
        ex = cls({"timeout": 10000, "enableRateLimit": True})
        try:
            await ex.load_markets()
            symbols_to_try = ["BDAG/USDT", "BDAG/USDT:USDT", "BDAG_USDT"]
            found = None
            for s in symbols_to_try:
                if s in ex.markets:
                    found = s
                    break
            if found is None:
                # scan markets for any BDAG
                bdag_matches = [s for s in ex.markets if "BDAG" in s.upper()]
                if bdag_matches:
                    found = bdag_matches[0]
            if found is None:
                result["error"] = "no BDAG market"
            else:
                ob = await ex.fetch_order_book(found, limit=5)
                if ob and ob.get("bids") and ob.get("asks"):
                    bid = float(ob["bids"][0][0])
                    ask = float(ob["asks"][0][0])
                    result["ok"] = True
                    result["symbol"] = found
                    result["bid"] = bid
                    result["ask"] = ask
                    result["gross_spread_bp"] = ((ask - bid) / bid) * 10000 if bid > 0 else None
                    result["bid_size"] = float(ob["bids"][0][1])
                    result["ask_size"] = float(ob["asks"][0][1])
        finally:
            await ex.close()
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return result

def _parse_rest(body, schema):
    """Try to extract (bid, ask, bid_size, ask_size) from a REST response."""
    try:
        if schema == "coinstore":
            d = body.get("data", {})
            bids = d.get("b") or d.get("bids") or []
            asks = d.get("a") or d.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "pionex":
            d = body.get("data", {})
            bids = d.get("bids") or []
            asks = d.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "biconomy":
            bids = body.get("bids") or []
            asks = body.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "weex":
            d = body.get("data", {}).get("tick", {}) if body.get("data") else {}
            bids = d.get("buys") or d.get("bids") or []
            asks = d.get("asks") or d.get("sells") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "p2b":
            r = body.get("result", {})
            bids = r.get("bids") or []
            asks = r.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "btse":
            bids = body.get("buyQuote") or body.get("bids") or []
            asks = body.get("sellQuote") or body.get("asks") or []
            if bids and asks:
                b = bids[0]; a = asks[0]
                if isinstance(b, dict):
                    return float(b["price"]), float(a["price"]), float(b.get("size", 0)), float(a.get("size", 0))
                return float(b[0]), float(a[0]), float(b[1]), float(a[1])
        if schema == "bitmart":
            d = body.get("data", {})
            bids = d.get("bids") or []
            asks = d.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "lbank":
            d = body.get("data", {})
            bids = d.get("bids") or []
            asks = d.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
        if schema == "binance":
            bids = body.get("bids") or []
            asks = body.get("asks") or []
            if bids and asks:
                return float(bids[0][0]), float(asks[0][0]), float(bids[0][1]), float(asks[0][1])
    except Exception:
        pass
    return None

async def probe_rest(session, label, url, schema):
    result = {"id": label, "ok": False, "error": None, "bid": None, "ask": None, "url": url}
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                result["error"] = f"HTTP {resp.status}"
                return result
            body = await resp.json(content_type=None)
            parsed = _parse_rest(body, schema)
            if parsed:
                bid, ask, bsz, asz = parsed
                result["ok"] = True
                result["bid"] = bid
                result["ask"] = ask
                result["bid_size"] = bsz
                result["ask_size"] = asz
                result["gross_spread_bp"] = ((ask - bid) / bid) * 10000 if bid > 0 else None
            else:
                result["error"] = f"parse failed; raw keys={list(body.keys())[:6] if isinstance(body, dict) else type(body).__name__}"
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return result

async def main():
    t0 = time.time()
    # Run ccxt probes in parallel (limit concurrency to avoid rate limits)
    ccxt_results = await asyncio.gather(*[probe_ccxt(eid) for eid in CCXT_CANDIDATES])

    # REST probes in parallel
    async with aiohttp.ClientSession(headers=HEADERS) as session:
        rest_results = await asyncio.gather(*[
            probe_rest(session, label, url, schema)
            for label, (url, schema) in REST_CANDIDATES.items()
        ])

    dt = time.time() - t0
    working_ccxt = [r for r in ccxt_results if r["ok"]]
    working_rest = [r for r in rest_results if r["ok"]]

    print(f"=== probe complete in {dt:.1f}s ===")
    print(f"\n=== CCXT: {len(working_ccxt)}/{len(ccxt_results)} working ===")
    for r in sorted(ccxt_results, key=lambda x: (not x["ok"], x["id"])):
        if r["ok"]:
            print(f"  ✓ {r['id']:15s}  bid={r['bid']:.8f}  ask={r['ask']:.8f}  spread={r['gross_spread_bp']:.1f}bp  bsz={r.get('bid_size',0):.0f}  asz={r.get('ask_size',0):.0f}  sym={r.get('symbol','?')}")
        else:
            print(f"  ✗ {r['id']:15s}  {r['error']}")

    print(f"\n=== REST: {len(working_rest)}/{len(rest_results)} working ===")
    for r in sorted(rest_results, key=lambda x: (not x["ok"], x["id"])):
        if r["ok"]:
            print(f"  ✓ {r['id']:15s}  bid={r['bid']:.8f}  ask={r['ask']:.8f}  spread={r['gross_spread_bp']:.1f}bp")
        else:
            print(f"  ✗ {r['id']:15s}  {r['error']}")

    # Cross-venue arb opportunity: find the biggest gap across working venues
    all_prices = []
    for r in working_ccxt + working_rest:
        mid = (r["bid"] + r["ask"]) / 2
        all_prices.append((r["id"], r["bid"], r["ask"], mid))
    if len(all_prices) >= 2:
        print(f"\n=== CROSS-VENUE ARB MATRIX ({len(all_prices)} venues) ===")
        by_bid = sorted(all_prices, key=lambda x: -x[1])
        by_ask = sorted(all_prices, key=lambda x: x[2])
        print(f"Highest bid: {by_bid[0][0]:15s} @ {by_bid[0][1]:.8f}")
        print(f"Lowest  ask: {by_ask[0][0]:15s} @ {by_ask[0][2]:.8f}")
        if by_ask[0][2] > 0 and by_bid[0][0] != by_ask[0][0]:
            gross_edge_bp = ((by_bid[0][1] - by_ask[0][2]) / by_ask[0][2]) * 10000
            print(f"Gross edge:  {gross_edge_bp:.1f} bp (buy {by_ask[0][0]} -> sell {by_bid[0][0]})")

    # Save summary
    out = {
        "timestamp": time.time(),
        "ccxt": ccxt_results,
        "rest": rest_results,
    }
    import os
    _here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(_here, "venue_probe_result.json"), "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSummary saved to runtime/venue_probe_result.json")

if __name__ == "__main__":
    asyncio.run(main())
