"""Holes in candle history: every real hole is asked for again (short 5m/15m ones too), and a hole the exchange itself
has no candles for (an outage on its side) is remembered, never asked for again, and shown by the data check as an
outage instead of a warning. Runs in a temporary folder with a fake exchange, never your real data."""
import _setup
import json, tempfile
from pathlib import Path
import numpy as np, pandas as pd
import fetch_candles as fc, data_check as D

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

M = 60_000
tmp = Path(tempfile.mkdtemp(prefix="gaps_test_"))
fc.DATA_DIR = tmp


class Ex:
    """Fake exchange with candles every `tf` minutes, except inside `outage` (it has nothing there)."""
    id = "fake"
    def __init__(s, now, tf=1, outage=None):
        s.now, s.tf, s.outage, s.calls, s.asked = now, tf * M, outage, 0, []
        s.timeframes = {f"{tf}m": tf * 60}
    def parse_timeframe(s, tf): return s.tf // 1000
    def milliseconds(s): return s.now
    def fetch_ohlcv(s, sym, tf, since=None, limit=1000):
        s.calls += 1; s.asked.append(since)
        t, out = (since + s.tf - 1) // s.tf * s.tf, []
        while t < min(since + 300 * s.tf, s.now + s.tf):
            if not (s.outage and s.outage[0] <= t <= s.outage[1]):
                out.append([t, 1.0, 2.0, 0.5, 1.5, 10.0])
            t += s.tf
        return out


def plant_hole(path, a, b):
    df = pd.read_parquet(path)
    df[(df.timestamp < a) | (df.timestamp > b)].to_parquet(path, index=False)


# ---- 1. which holes are worth asking about ----
check("a 9-candle hole at 5m (45 minutes) is asked about (it used to need 10 candles)", fc.holes(np.array([0, 10 * 5 * M]), 5 * M) != [])
check("a single missing 15m candle is asked about", fc.holes(np.array([0, 2 * 15 * M]), 15 * M) != [])
check("1m: holes under 10 minutes (quiet minutes with no trades) still cost nothing", fc.holes(np.array([0, M, 6 * M]), M) == [])

# ---- 2. a 5m hole a hiccup left gets filled ----
now = 100_000 * 5 * M
ex = Ex(now, tf=5)
fc.update(ex, "A/USD", "5m", 2, quiet=True)
p = fc.file_for("fake", "A/USD", "5m")
hole = (now - 200 * 5 * M, now - 192 * 5 * M)             # 9 candles
plant_hole(p, *hole)
fc.ASKED_GAPS.clear()
df = fc.update(ex, "A/USD", "5m", 2, quiet=True)
check("5m: a 9-candle hole is downloaded again - no gap left", (np.diff(df.timestamp.to_numpy()) == 5 * M).all())

# ---- 3. an outage at the exchange: remembered once confirmed, never asked again ----
now = 200_000 * M
out = (now - 300 * M, now - 254 * M)                       # 47 minutes the exchange has no candles for
ex = Ex(now, outage=out)
fc.update(ex, "B/USD", "1m", 1, quiet=True)               # first download (steps over the empty stretch)
p = fc.file_for("fake", "B/USD", "1m")
ts = pd.read_parquet(p).timestamp.to_numpy()
check("outage: the download leaves the hole (the exchange has nothing there)", not ((ts >= out[0]) & (ts <= out[1])).any())
fc.ASKED_GAPS.clear()
fc.update(ex, "B/USD", "1m", 1, quiet=True)               # asks once more - still nothing
gaps = json.loads((tmp / "candle_gaps.json").read_text())
row = gaps.get("fake B/USD 1m", [[None, None, None]])[0]
check("outage: the confirmed hole is written to data/candle_gaps.json", row[:2] == [out[0], out[1]], gaps)
check("outage: asked 1h+ after it ended, so it counts as final", fc.gap_final(row, M), row)
for _ in range(3):                                          # three restarts later
    fc.ASKED_GAPS.clear(); c0 = ex.calls
    fc.update(ex, "B/USD", "1m", 1, quiet=True)
check("outage: never asked for again, even after a restart (1 request = the normal refresh)", ex.calls - c0 == 1, ex.calls - c0)

# ---- 4. a hole confirmed too soon after it ended is asked again an hour later ----
now = 300_000 * M
out = (now - 40 * M, now - 20 * M)                         # ended 20 minutes ago - the exchange may still be catching up
ex = Ex(now, outage=out)
fc.update(ex, "C/USD", "1m", 1, quiet=True)
fc.ASKED_GAPS.clear()
fc.update(ex, "C/USD", "1m", 1, quiet=True)
row = json.loads((tmp / "candle_gaps.json").read_text())["fake C/USD 1m"][0]
check("recent hole: written, but not final yet", not fc.gap_final(row, M), row)
ex.outage = None                                           # the exchange filled it in after all
ex.now += 30 * M; c0 = ex.calls; fc.update(ex, "C/USD", "1m", 1, quiet=True)
check("recent hole: not asked again within the hour", ex.calls - c0 == 1, ex.calls - c0)
ex.now += 40 * M
df = fc.update(ex, "C/USD", "1m", 1, quiet=True)
check("recent hole: asked again after an hour, and filled once the exchange has it",
      (np.diff(df.timestamp.to_numpy()) == M).all())

# ---- 5. the data check: an outage is info, a real hole is still a warning ----
NOW = 280 * 1440 * M                                       # on every timeframe's grid
def frame(tf_ms, n, skip=()):
    t = [NOW - (i + 1) * tf_ms for i in range(n)][::-1]
    t = [x for x in t if not any(a <= x <= b for a, b in skip)]
    return pd.DataFrame(dict(timestamp=t, open=1.0, high=2.0, low=0.5, close=1.5, volume=1.0))
o1 = (NOW - 300 * M, NOW - 254 * M)
frames = {"1m": frame(M, 1400, [o1]), "5m": frame(5 * M, 2000, [o1]), "15m": frame(15 * M, 5000, [o1]),
          "1h": frame(60 * M, 2000), "4h": frame(240 * M, 1000), "1d": frame(1440 * M, 300)}
warn = lambda iss: [i for i in iss if i["level"] in ("warn", "bad") and "missing" in i["text"]]
before = D.check_candles("BTC", frames, NOW)
check("data check: the outage shows as warnings without the gap list (as on your PC: 1m, 5m, 15m)", len(warn(before)) == 3, warn(before))
gl = {"1m": [o1], "5m": [((o1[0] + 5 * M - 1) // (5 * M) * 5 * M, o1[1] // (5 * M) * 5 * M)],
      "15m": [((o1[0] + 15 * M - 1) // (15 * M) * 15 * M, o1[1] // (15 * M) * 15 * M)]}
after = D.check_candles("BTC", frames, NOW, gaps=gl)
check("data check: with the confirmed gaps they're no longer warnings", warn(after) == [], warn(after))
check("data check: ...listed as an outage at Coinbase instead (info)",
      sum(1 for i in after if i["level"] == "info" and "Coinbase itself has no data" in i["text"]) == 3,
      [i["text"] for i in after if i["level"] == "info"])
f2 = dict(frames, **{"5m": frame(5 * M, 2000, [o1, (NOW - 900 * M, NOW - 880 * M)])})
check("data check: a hole that isn't a confirmed outage is still a warning",
      len(warn(D.check_candles("BTC", f2, NOW, gaps=gl))) == 1)
(tmp / "candle_gaps.json").write_text(json.dumps({"coinbase BTC/USD 5m": [[1, 2, 3]]}))
check("data check: reads data/candle_gaps.json", D.known_gaps("BTC/USD", "5m", tmp) == [(1, 2)])

# ---- 6. a damaged gap list doesn't stop the candles ----
(tmp / "candle_gaps.json").write_text("{cut short")
try:
    fc.ASKED_GAPS.clear(); fc.update(Ex(now), "B/USD", "1m", 1, quiet=True); ok = True
except Exception as e:
    ok = repr(e)
check("damaged gap list: candles keep updating (the file is set aside in data/damaged)", ok is True and
      any((tmp / "damaged").rglob("candle_gaps*")), ok)

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
