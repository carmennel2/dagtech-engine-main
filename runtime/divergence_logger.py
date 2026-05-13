"""Samples lbank/bitmart/coinstore/pionex.us/pionex.com every 60s.
Writes JSONL to runtime/divergence.jsonl.
"""
import json, time, statistics, traceback
import urllib.request

INTERVAL = 60
import os as _os
OUTFILE = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "divergence.jsonl")

VENUES = {
    "lbank":      "https://api.lbkex.com/v2/depth.do?symbol=bdag_usdt&size=5",
    "bitmart":    "https://api-cloud.bitmart.com/spot/quotation/v3/books?symbol=BDAG_USDT&limit=5",
    "coinstore":  "https://api.coinstore.com/api/v1/market/depth/BDAGUSDT",
    "pionex_us":  "https://api.pionex.us/api/v1/market/depth?symbol=BDAG_USDT&limit=5",
    "pionex_com": "https://api.pionex.com/api/v1/market/depth?symbol=BDAG_USDT&limit=5",
}

HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

def fetch(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())

def mid(body, venue):
    try:
        if venue == "lbank":
            d = body["data"]
            bid = float(d["bids"][0][0]); ask = float(d["asks"][0][0])
        elif venue == "bitmart":
            d = body["data"]
            bid = float(d["bids"][0][0]); ask = float(d["asks"][0][0])
        elif venue == "coinstore":
            d = body["data"]
            bid = float(d["b"][0][0]); ask = float(d["a"][0][0])
        elif venue.startswith("pionex"):
            d = body["data"]
            bid = float(d["bids"][0][0]); ask = float(d["asks"][0][0])
        else:
            return None
        return (bid + ask) / 2.0
    except Exception:
        return None

def sample():
    mids = {}
    for name, url in VENUES.items():
        try:
            body = fetch(url)
            m = mid(body, name)
            if m and m > 0:
                mids[name] = m
        except Exception:
            pass
    if len(mids) < 3:
        return None
    cluster_keys = [k for k in ["lbank", "bitmart", "coinstore"] if k in mids]
    if len(cluster_keys) < 2:
        return None
    cluster_mid = statistics.median([mids[k] for k in cluster_keys])
    rec = {"ts": time.time(), "mids": mids, "cluster_mid": cluster_mid}
    for px in ["pionex_us", "pionex_com"]:
        if px in mids and cluster_mid > 0:
            rec[f"{px.split('_')[1]}_premium_bp"] = ((mids[px] - cluster_mid) / cluster_mid) * 10000
    return rec

def main():
    print(f"divergence_logger started, interval={INTERVAL}s", flush=True)
    while True:
        try:
            rec = sample()
            if rec:
                with open(OUTFILE, "a") as f:
                    f.write(json.dumps(rec) + "\n")
        except Exception:
            traceback.print_exc()
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
