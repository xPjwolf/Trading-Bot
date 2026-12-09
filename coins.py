"""
coins.py - which coins the terminal follows, and the per-coin settings that depend on price.

Price-dependent settings (order-book bucket size, decimals shown) are worked out from each coin's price the first
time it's seen and then SAVED in data/coins.json, so stored order-book history keeps one consistent bucket size.
BTC keeps the $25 bucket it has always used.
"""

import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import math
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
META = HERE / "data" / "coins.json"

# symbol on the spot exchanges; book_poll = seconds between order-book reads (live price, exits, ladder);
# book_every = seconds between SAVED snapshots (history/heatmap - kept at the old rate so files don't balloon);
# how many futures markets to track on Coinalyze, and whether 1-minute futures data is collected
COINS = {
    "BTC": dict(symbol="BTC/USD", name="Bitcoin", book_poll=2, book_every=5, futures_markets=8, futures_1m=True),
    "ETH": dict(symbol="ETH/USD", name="Ethereum", book_poll=3, book_every=10, futures_markets=4, futures_1m=False),
    "SOL": dict(symbol="SOL/USD", name="Solana", book_poll=3, book_every=10, futures_markets=4, futures_1m=False),
    "ZEC": dict(symbol="ZEC/USD", name="Zcash", book_poll=3, book_every=10, futures_markets=4, futures_1m=False),
}
ORDER = list(COINS)
BTC_TIERS = [15, 25, 35, 45, 65]      # the wall-line sizes you picked for BTC
BUCKET_FRACTION = 25 / 90_000         # BTC's $25 bucket at ~$90k: ~0.028% of price

_lock = threading.Lock()
try:
    _meta = json.loads(META.read_text(encoding="utf-8"))
except Exception:
    _meta = {}
_meta.setdefault("bucket", {}).setdefault("BTC", 25.0)
_meta.setdefault("tiers", {})


def _save():
    try:
        META.parent.mkdir(parents=True, exist_ok=True)
        tmp = META.with_suffix(".tmp")
        tmp.write_text(json.dumps(_meta, indent=1), encoding="utf-8")
        atomic_replace(tmp, META)
    except Exception:
        pass


def nice(x):
    """Round to 1, 2 or 5 x a power of ten (0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 25 ...)."""
    if x <= 0:
        return 1.0
    e = math.floor(math.log10(x))
    f = x / 10 ** e
    step = 1 if f < 1.5 else 2 if f < 3.5 else 5 if f < 7.5 else 10
    return round(step * 10 ** e, 10)


def bucket(coin, price=None):
    """Order-book price bucket for a coin. Decided once from its price, then kept forever (data/coins.json)."""
    with _lock:
        b = _meta["bucket"].get(coin)
        if b is None and price:
            b = nice(price * BUCKET_FRACTION)
            _meta["bucket"][coin] = b
            _save()
        return b


def decimals(coin, price=None):
    """Decimals worth showing: whole dollars for BTC ($25 buckets), cents for the others, more for tiny prices."""
    b = bucket(coin, price)
    if not b:
        return 2
    return 0 if b >= 5 else 2 if b >= 0.01 else 4


def tiers(coin):
    """Wall-size choices for the 'lines' dropdown (in coins)."""
    if coin == "BTC":
        return BTC_TIERS
    with _lock:
        return _meta["tiers"].get(coin)


def learn_tiers(coin, sizes, now):
    """New coins: pick the wall sizes from their own order book - the sizes that only the largest ~5%, 2.5%, 1%,
    0.5% and 0.2% of price levels reach - rounded to 2 significant figures. Re-checked every 6 hours."""
    if coin == "BTC" or len(sizes) < 50:
        return
    with _lock:
        rec = _meta["tiers_at"] = _meta.get("tiers_at", {})
        if coin in _meta["tiers"] and now - rec.get(coin, 0) < 6 * 3600:
            return
        s = sorted(sizes)
        out = []
        for q in (0.95, 0.975, 0.99, 0.995, 0.998):
            v = s[min(len(s) - 1, int(q * len(s)))]
            out.append(float(f"{v:.2g}") if v > 0 else 0.0)
        for k in range(1, len(out)):                      # keep them strictly increasing
            if out[k] <= out[k - 1]:
                out[k] = float(f"{out[k - 1] * 1.3:.2g}")
        _meta["tiers"][coin] = out
        rec[coin] = now
        _save()


def fp(x, coin=None):
    """Price text: whole dollars from $1,000 up, cents below (or the coin's own decimals when known)."""
    if x is None:
        return "--"
    d = decimals(coin) if coin and bucket(coin) else (0 if abs(x) >= 5000 else 2 if abs(x) >= 1 else 4)
    return f"{x:,.{d}f}"
