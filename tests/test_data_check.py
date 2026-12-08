"""Data check: clean data reports nothing serious, and every kind of planted fault is caught."""
import _setup
import numpy as np, pandas as pd
import data_check as D, fetch_candles as fc

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

MIN = 60_000
rng = np.random.default_rng(3)
NOW = (1_765_000_000_000 // (1440 * MIN)) * (1440 * MIN) + 13 * 60 * MIN + 30_000    # 13:00:30 UTC
n1 = 3 * 1440
t1 = NOW - (NOW % MIN) - n1 * MIN
close = 3000 * np.exp(np.cumsum(rng.normal(0, 0.0008, n1)))
open_ = np.r_[3000, close[:-1]]
w = np.abs(rng.normal(0, 1.5, n1))
m1 = pd.DataFrame({"timestamp": t1 + np.arange(n1) * MIN, "open": open_, "high": np.maximum(open_, close) + w,
                   "low": np.minimum(open_, close) - w, "close": close, "volume": rng.gamma(2, 5, n1)})
def frames_from(m1):
    fr = {"1m": m1}
    for tf in ["5m", "15m", "30m", "1h", "4h", "1d"]:
        fr[tf] = fc.resample(m1, D.TF_MS[tf])
    return fr
def levels(issues, area=None):
    return [i["level"] for i in issues if area is None or i["area"] == area]
def has(issues, level, words):
    return any(i["level"] == level and words in i["text"] for i in issues)

clean = frames_from(m1)
iss = D.check_candles("ETH", clean, NOW)
check("clean candles: no warnings or problems", not [l for l in levels(iss) if l in ("warn", "bad")], iss)

# a few quiet minutes (no trades) -> only a note
q = m1.drop(index=[n1 - 100, n1 - 101, n1 - 300]).reset_index(drop=True)
iss = D.check_candles("ZEC", {**clean, "1m": q}, NOW)
check("a few minutes with no trades: just a note", has(iss, "info", "no candle") and "warn" not in levels(iss, "candles") and "bad" not in levels(iss), iss)

# planted candle faults
f = {k: v.copy() for k, v in clean.items()}
f["5m"] = pd.concat([f["5m"], f["5m"].iloc[[-50]]])                              # duplicate
iss = D.check_candles("BTC", f, NOW)
check("duplicate candle caught", has(iss, "bad", "duplicate"), iss)

f = {k: v.copy() for k, v in clean.items()}
x = f["15m"]; f["15m"] = pd.concat([x.iloc[:-10], x.iloc[-5:], x.iloc[-10:-5]])     # out of order
check("out-of-order candles caught", has(D.check_candles("BTC", f, NOW), "bad", "out of time order"))

f = {k: v.copy() for k, v in clean.items()}
f["5m"].loc[f["5m"].index[-30], "high"] = f["5m"]["close"].iloc[-30] * 0.98           # high below close
check("impossible price caught", has(D.check_candles("BTC", f, NOW), "bad", "impossible prices"))

f = {k: v.copy() for k, v in clean.items()}
f["5m"] = f["5m"].drop(index=f["5m"].index[-60:-48])                                    # an hour missing
iss = D.check_candles("BTC", f, NOW)
check("missing 5m candles caught (warning)", has(iss, "warn", "missing candle"), iss)

f = {k: v.copy() for k, v in clean.items()}
f["5m"]["timestamp"] = f["5m"]["timestamp"] + 60_000                                    # off the grid
check("misaligned candles caught", has(D.check_candles("BTC", f, NOW), "bad", "not on the 5m grid"))

old = {k: v[v["timestamp"] < NOW - 40 * MIN] for k, v in clean.items()}                 # stopped 40 min ago
check("stale candles caught", has(D.check_candles("BTC", old, NOW), "bad", "stopped updating"))

f = {k: v.copy() for k, v in clean.items()}
idx = f["5m"].index[-200:]
f["5m"].loc[idx, "close"] = f["5m"].loc[idx, "close"] * 1.004                           # 5m disagrees with 1m
check("5m disagreeing with 1m caught", has(D.check_candles("BTC", f, NOW), "warn", "disagree"))

f = {k: v.copy() for k, v in clean.items()}
i = f["5m"].index[-20]; f["5m"].loc[i, "high"] = f["5m"].loc[i, "close"] * 1.2          # wild print
check("huge candle noted", has(D.check_candles("BTC", f, NOW), "info", "15x the usual"))

check("still-downloading coin is skipped, not flagged", levels(D.check_candles("SOL", {}, NOW, loading=True)) == ["info"])

# prices / order books
books = {"coinbase": dict(mid=3000.0, ts=NOW - 2000), "kraken": dict(mid=3001.0, ts=NOW - 4000),
         "gemini": dict(mid=2999.5, ts=NOW - 3000)}
check("prices agree: nothing to report", D.check_prices("ETH", books, 3000.4, NOW) == [])
b2 = dict(books, bitstamp=dict(mid=3060.0, ts=NOW - 1000))
check("exchange 2% off the others caught", has(D.check_prices("ETH", b2, 3000.0, NOW), "bad", "away from the other exchanges"))
b3 = dict(books, kraken=dict(mid=3001.0, ts=NOW - 400_000))
check("stopped order book caught", has(D.check_prices("ETH", b3, 3000.0, NOW, {"kraken": "Kraken"}), "bad", "Kraken order book stopped"))
check("chart price lagging the books caught", has(D.check_prices("ETH", books, 3030.0, NOW), "warn", "chart price"))

# futures delta coverage
c5 = clean["5m"]
vol = [[int(t), 100.0, 55.0] for t in c5["timestamp"]]
check("full futures delta: nothing to report", D.check_futures("ETH", vol, c5, NOW) == [])
gap = [r for r in vol if not (NOW - 6 * 3600_000 <= r[0] < NOW - 3 * 3600_000)]
iss = D.check_futures("ETH", gap, c5, NOW)
check("3 hours of missing delta caught (warning)", has(iss, "warn", "no futures delta"), iss)
one = [r for r in vol if r[0] != int(c5["timestamp"].iloc[-30])]
check("one missing bar is only a note", levels(D.check_futures("ETH", one, c5, NOW)) == ["info"])
badv = vol[:-5] + [[vol[-5][0], 100.0, 140.0]] + vol[-4:]
check("impossible futures bar caught", has(D.check_futures("ETH", badv, c5, NOW), "bad", "impossible"))
newest = [r for r in vol if r[0] < int(c5["timestamp"].iloc[-1]) - 300_000]
check("the newest candles' delta (still on its way) isn't flagged", D.check_futures("ETH", newest, c5, NOW) == [])

# exits
tr = [dict(side="long", entry=3000.0, stop=2970.0, target=3060.0, bot="Project")]
check("open trade inside its stop/target: fine", D.check_exits("ETH", tr, 3010.0) == [])
check("price past the stop with trade still open caught", has(D.check_exits("ETH", tr, 2950.0), "bad", "still open"))
check("short past its target caught", has(D.check_exits("ETH", [dict(side="short", entry=3000.0, stop=3030.0, target=2940.0)], 2900.0), "bad", "past its stop/target"))

rep = D.summarize(D.check_prices("ETH", b2, 3000.0, NOW) + [dict(coin="ETH", area="x", level="info", text="n")], NOW, 0.1)
check("summary: worst level and counts", rep["worst"] == "bad" and rep["counts"]["bad"] == 1 and rep["counts"]["info"] == 1
      and rep["issues"][0]["level"] == "bad")
check("summary text", D.describe(rep).startswith("1 problem") and D.describe(D.summarize([], NOW, 0)) == "all clear")
print(f"\n{sum(R)}/{len(R)} passed")
