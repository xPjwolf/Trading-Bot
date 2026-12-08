"""Data upkeep: candle files are saved safely, the futures delta survives a change in the tracked markets, and the
data check finds (and sets aside) data files a crash left damaged. Everything runs in temporary folders."""
import _setup
import tempfile, time
from pathlib import Path
import numpy as np, pandas as pd
import fetch_candles as fc, open_interest as oi, data_check as D

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

M = 60_000
tmp = Path(tempfile.mkdtemp(prefix="maint_test_"))


def candles(n, t0=0):
    t = t0 + np.arange(n) * M
    return pd.DataFrame({"timestamp": t, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0})


# ---------- 1. a save that dies half way never damages the saved candle file ----------
class Ex:
    id = "fake"; timeframes = {"1m": 60}
    def __init__(s, now): s.now = now
    def parse_timeframe(s, tf): return 60
    def milliseconds(s): return s.now
    def fetch_ohlcv(s, sym, tf, since=None, limit=1000):
        t = (since + M - 1) // M * M
        out = []
        while t < min(since + 300 * M, s.now):
            out.append([t, 1, 2, 0.5, 1.5, 10]); t += M
        return out

fc.DATA_DIR = tmp
now = 20_000 * M
path = fc.file_for("fake", "X/USD", "1m")
candles(100, now - 200 * M).to_parquet(path, index=False)
real = pd.DataFrame.to_parquet

def dies_half_way(self, p, *a, **k):            # writes the start of the file, then the PC "loses power"
    Path(p).write_bytes(b"PAR1 half a file")
    raise OSError("power cut")

pd.DataFrame.to_parquet = dies_half_way
try:
    fc.update(Ex(now), "X/USD", "1m", 7, quiet=True)
except OSError:
    pass
finally:
    pd.DataFrame.to_parquet = real
try:
    kept = len(pd.read_parquet(path))
except Exception as e:
    kept = repr(e)
check("save cut short: the old candle file is still whole", kept == 100, kept)

df = fc.update(Ex(now), "X/USD", "1m", 7, quiet=True)
check("normal save still works and leaves no temp file", len(pd.read_parquet(path)) == len(df) > 100
      and not list(tmp.glob("*.tmp")), len(df))

# Windows refuses the swap while another program has the file open for a moment: wait and retry
calls = []
real_replace = Path.replace
def busy_twice(self, target):
    calls.append(1)
    if len(calls) <= 2:
        raise PermissionError("file in use")
    return real_replace(self, target)
Path.replace = busy_twice
try:
    fc.save_parquet(candles(5), tmp / "busy.parquet")
    ok = len(pd.read_parquet(tmp / "busy.parquet")) == 5
except Exception as e:
    ok = repr(e)
finally:
    Path.replace = real_replace
check("file briefly in use: save waits and succeeds", ok is True and len(calls) == 3, (ok, len(calls)))


# ---------- 2. futures delta survives a change in the tracked markets ----------
coin = "ETH"
T = 1_765_000_000_000 // 300_000 * 300_000
ts = T + np.arange(200) * 300_000
rows = []
for i, t in enumerate(ts):
    for s in ("A", "B"):
        rows.append((int(t), s, 10.0, 6.0))
    if i < 100:
        rows.append((int(t), "OLD", 5.0, 2.0))     # a market that was dropped half way through
vol = pd.DataFrame(rows, columns=["t", "symbol", "v", "bv"])
key = (coin, "volume", oi._resolve("volume", "5m", coin))
oi._cache[key] = vol; oi._stamp[key] = oi._stamp.get(key, 0) + 1
saved = dict(oi.SYMBOLS)
oi.SYMBOLS[coin] = ["A", "B"]
s = oi.volume_series("5m", coin)
check("dropped market: delta still there for every candle", len(s) == 200, len(s))
check("dropped market: totals only count the markets tracked now", s and s[0][1] == 20.0 and s[0][2] == 12.0,
      s[:1])
# open interest: the dropped market's last value is not carried forward forever
oirows = [(int(t), sym, 100.0) for t in ts for sym in ("A", "B")] + [(int(t), "OLD", 50.0) for t in ts[:100]]
okey = (coin, "oi", oi._resolve("oi", "5m", coin))
oi._cache[okey] = pd.DataFrame(oirows, columns=["t", "symbol", "oi"]); oi._stamp[okey] = oi._stamp.get(okey, 0) + 1
o = oi.series("5m", coin)
check("dropped market: open interest isn't padded with its stale value", o and o[-1][1] == 200.0, o[-1:])
# nothing known about the tracked markets (first run / tests): everything is used, as before
oi.SYMBOLS.pop(coin, None); oi._stamp[key] += 1
check("unknown market list: behaves as before", oi.volume_series("5m", coin) is not None)
oi.SYMBOLS.clear(); oi.SYMBOLS.update(saved)

# a newly tracked market gets its history downloaded once (not just the last 15 minutes)
asked = {}
def fake_call(path, key, n_calls=1, **params):
    asked.update(params)
    return [{"symbol": sym, "history": []} for sym in params["symbols"].split(",")]
real_call, real_path = oi.call, oi.path_for
oi.call = fake_call
oi.path_for = lambda feed, interval, coin="BTC": tmp / "fut" / coin / feed / f"{interval}.parquet"
k2 = ("SOL", "volume", "5min")
old = pd.DataFrame([(int(time.time() - 600) * 1000, "A", 1.0, 0.5)], columns=["t", "symbol", "v", "bv"])
oi._cache[k2] = old
oi.fetch("key", ["A"], "volume", "5min", "SOL")
recent = int(time.time()) - asked["from"]
oi._cache[k2] = old
oi.fetch("key", ["A", "NEW"], "volume", "5min", "SOL")
full = int(time.time()) - asked["from"]
oi.call, oi.path_for = real_call, real_path
check("same markets: only the newest bars are asked for", recent < 3600, recent)
check("new market: full history asked for once", full >= oi.INTERVALS["5min"][1] - 5, full)


# ---------- 3. data check finds damaged files and sets them aside ----------
d = tmp / "data"
(d / "futures_volume").mkdir(parents=True)
(d / "futures" / "ZEC" / "open_interest").mkdir(parents=True)
book = d / "orderbook" / "coinbase_BTC-USD"; summ = d / "orderbook" / "coinbase_BTC-USD_5m"
book.mkdir(parents=True); summ.mkdir(parents=True)
NOW = int(pd.Timestamp("2026-12-08 12:30", tz="UTC").timestamp() * 1000)
good = candles(10)
good.to_parquet(d / "coinbase_BTC-USD_1m.parquet", index=False)
(d / "coinbase_ETH-USD_5m.parquet").write_bytes(b"PAR1 cut short")                 # damaged candles
good.to_parquet(d / "futures_volume" / "5min.parquet", index=False)
(d / "futures" / "ZEC" / "open_interest" / "1hour.parquet").write_bytes(b"")       # empty futures file
good.to_parquet(book / "2026-12-08_10.parquet", index=False)
(book / "2026-12-08_11.parquet").write_bytes(b"garbage")                          # damaged finished hour
(book / "2026-12-08_12.parquet").write_bytes(b"being written")                    # the hour being recorded
(summ / "2026-12-08_10.parquet").write_bytes(b"garbage")                          # damaged summary
iss, damaged = D.check_files(d, NOW)
names = sorted(p.name for _, p in damaged)
check("damaged files found (candles, futures, order book, summary)",
      names == ["1hour.parquet", "2026-12-08_10.parquet", "2026-12-08_11.parquet", "coinbase_ETH-USD_5m.parquet"],
      names)
check("the hour being recorded is left alone", not any(p.stem == "2026-12-08_12" for _, p in damaged))
check("good files pass", not any(p.name in ("coinbase_BTC-USD_1m.parquet", "5min.parquet") for _, p in damaged))
check("damaged data reported as a problem", sum(i["level"] == "bad" for i in iss) == 3
      and sum(i["level"] == "warn" for i in iss) == 1, iss)

msgs = []
D.repair_files(d, damaged, say=msgs.append)
check("repair: summary removed (the terminal rebuilds it)", not (summ / "2026-12-08_10.parquet").exists())
check("repair: other damaged files moved to data/damaged, not deleted",
      (d / "damaged" / "coinbase_ETH-USD_5m.parquet").exists()
      and (d / "damaged" / "orderbook" / "coinbase_BTC-USD" / "2026-12-08_11.parquet").exists()
      and (d / "damaged" / "futures" / "ZEC" / "open_interest" / "1hour.parquet").exists())
check("repair: good files untouched", len(pd.read_parquet(d / "coinbase_BTC-USD_1m.parquet")) == 10
      and (book / "2026-12-08_12.parquet").exists())
iss2, damaged2 = D.check_files(d, NOW)
check("after repair: nothing damaged (data/damaged isn't checked)", not damaged2, damaged2)

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
