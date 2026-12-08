"""Speed fixes after the Project copies were added: futures series are cached until new data arrives, the bots'
live price skips adding up whole order books, and the bot panel's feed stays small."""
import sys, json, threading, time; import _setup
import numpy as np, pandas as pd
import open_interest as oi
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

# ---------- futures series cache ----------
T0 = 1_797_000_000_000 - 1_797_000_000_000 % 86_400_000
def vol_df(n, seed):
    r = np.random.default_rng(seed)
    rows = [(T0 + k * 300_000, s, float(r.uniform(10, 50)), float(r.uniform(5, 25))) for k in range(n) for s in ("A", "B")]
    return pd.DataFrame(rows, columns=["t", "symbol", "v", "bv"])
key = ("BTC", "volume", oi._resolve("volume", "5m", "BTC"))
oi._cache[key] = vol_df(500, 1); oi._stamp[key] = 1
a = oi.volume_series("5m", "BTC")
b = oi.volume_series("5m", "BTC")
check("same answer comes from the cache while no new data arrived", a is b and len(a) > 0, len(a))
df = oi._cache[key]
g = df.groupby("t")[["v", "bv"]].sum()
check("cached answer matches the data", abs(a[-1][1] - round(g["v"].iloc[-1], 3)) < 1e-6 and a[-1][0] == int(g.index[-1]))
new = vol_df(501, 2)                                    # new data: the worker swaps in a new table and bumps the stamp
with oi._lock:
    oi._cache[key] = new; oi._stamp[key] += 1
c = oi.volume_series("5m", "BTC")
g2 = new.groupby("t")[["v", "bv"]].sum()
check("new futures data -> recomputed (never a stale delta)", c is not a and abs(c[-1][1] - round(g2["v"].iloc[-1], 3)) < 1e-6, (len(a), len(c)))
check("timeframes are cached separately", oi.volume_series("15m", "BTC") is not c)
t = time.time()
for _ in range(200): oi.volume_series("5m", "BTC")
check("200 cached calls take well under 0.1s (the bots ask ~12 times a second)", time.time() - t < 0.1, f"{time.time() - t:.4f}s")

# ---------- the bots' live price ----------
src = open(_setup.ROOT / "terminal.py").read()
class Rob:
    @staticmethod
    def find_walls(rows, mid, w, top=4): return []
LOCK = threading.Lock()
now = int(time.time() * 1000)
def book(mid, age=0):
    return dict(ts=now - age, mid=mid, rows=[("bid", mid - k, 1.0) for k in range(1, 400)] + [("ask", mid + k, 1.0) for k in range(1, 400)])
COIN = {"BTC": dict(books={"coinbase": book(100.0), "kraken": book(100.4), "gemini": book(99.0, age=60_000)},
                    names={}, primary="coinbase")}
ns = dict(LOCK=LOCK, COIN=COIN, time=time, rob=Rob, STATE={})
exec(src[src.index("def aggregate_book"):src.index("def exchange_list")], ns)
check("cheap price == the order book's mid (main exchange live)", ns["book_mid"]("BTC") == ns["aggregate_book"]("BTC")["mid"] == 100.0)
COIN["BTC"]["books"]["coinbase"]["ts"] = now - 60_000   # main exchange stale -> average of the live ones
check("cheap price == the order book's mid (main exchange stale)", abs(ns["book_mid"]("BTC") - ns["aggregate_book"]("BTC")["mid"]) < 1e-9,
      ns["book_mid"]("BTC"))
for b in COIN["BTC"]["books"].values(): b["ts"] = now - 60_000
check("no live books -> no price (falls back to the last candle)", ns["book_mid"]("BTC") is None and ns["aggregate_book"]("BTC") is None)

# ---------- page side ----------
check("bot panel asks only for the chart's coin and the open tab", "/api/bots?bot=${myTab}${cq()}" in src)
check("timed refreshes don't pile up while the terminal is busy", "function poll(fn)" in src and "setInterval(() => tick(" not in src)
check("price shared by all bots for half a second", "_px = {}" in src and "book_mid(coin)" in src)
print(f"\n{sum(R)}/{len(R)} passed")
