"""Phase 1 data-collection fixes. Each check failed on the code before the fix. Everything runs in temporary
folders with fake exchanges / a fake Coinalyze, never your real data.

  candles     the newest saved candles are re-checked (an exchange can revise a candle after it closes, or a PC clock
              running ahead saved one too early); a hole a hiccup left inside saved history is downloaded again;
              an unreadable candle file is set aside instead of stopping that coin's candles; saved rows are clean
  order books an unreadable file for the hour being recorded no longer stops that exchange's recording for the hour;
              saving waits while Windows has the file open
  futures     a "file in use" error while saving is no longer taken for a rejected key; one download that keeps
              failing no longer holds up every other coin's data; a malformed bar is skipped; an unreadable file is
              set aside and downloaded again
  backups     half-copied files left by a shutdown are cleared; two backups at once take turns; a copy that came
              out the wrong size never replaces the good one
  data check  repeated / blank rows inside futures files are reported
"""
import _setup
import tempfile, threading, time, zipfile
from pathlib import Path
import numpy as np, pandas as pd
import fetch_candles as fc, record_orderbook as rob, open_interest as oi, backup_data as bk, data_check as D

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

M = 60_000
tmp = Path(tempfile.mkdtemp(prefix="collect_test_"))
fc.DATA_DIR = tmp


class Ex:
    """Fake exchange: one candle a minute. `revise` changes candles after the fact, `blank` answers nothing for some
    windows (a hiccup) while `blank_times` > 0."""
    id = "fake"; timeframes = {"1m": 60}
    def __init__(s, now): s.now, s.vol, s.blank, s.blank_times, s.calls = now, {}, None, 0, 0
    def parse_timeframe(s, tf): return 60
    def milliseconds(s): return s.now
    def fetch_ohlcv(s, sym, tf, since=None, limit=1000):
        s.calls += 1
        if s.blank and s.blank_times and s.blank[0] <= since < s.blank[1]:
            s.blank_times -= 1
            return []
        t, out = (since + M - 1) // M * M, []
        while t < min(since + 300 * M, s.now + M):          # includes the candle still forming
            out.append([t, 1.0, 2.0, 0.5, 1.5, s.vol.get(t, 10.0)])
            t += M
        return out


# ---------- candles: the newest saved candle is re-checked ----------
now = 30_000 * M
ex = Ex(now)
last = now - M                                            # the newest finished minute
ex.vol[last] = 1.0                                        # saved while the exchange still had it incomplete
fc.update(ex, "X/USD", "1m", 1, quiet=True)
path = fc.file_for("fake", "X/USD", "1m")
v0 = float(pd.read_parquet(path).set_index("timestamp").loc[last, "volume"])
ex.vol[last] = 7.0                                        # the exchange finalized it a few seconds later
ex.now += 30_000                                          # next refresh, same minute
fc.update(ex, "X/USD", "1m", 1, quiet=True)
v1 = float(pd.read_parquet(path).set_index("timestamp").loc[last, "volume"])
check("candles: a candle the exchange revised after we saved it gets the final numbers", v0 == 1.0 and v1 == 7.0, (v0, v1))
saved = pd.read_parquet(path)
check("candles: never saves the candle still forming", int(saved["timestamp"].max()) + M <= ex.now)
ex.now = now - 20_000                                     # PC clock 20s behind: a candle saved "early" (clock ahead)
check("candles: re-check costs no extra requests (same single request at the live edge)",
      (lambda c0: (fc.update(ex, "X/USD", "1m", 1, quiet=True), ex.calls - c0)[1])(ex.calls) == 1)

# ---------- candles: a hole a hiccup left inside history is filled ----------
fc.ASKED_GAPS.clear()
p2 = fc.file_for("fake", "Y/USD", "1m")
ex2 = Ex(now)
ex2.blank, ex2.blank_times = (now - 900 * M, now - 600 * M), 1   # one window comes back empty, once
fc.update(ex2, "Y/USD", "1m", 1, quiet=True)
n_first = len(pd.read_parquet(p2))
fc.update(ex2, "Y/USD", "1m", 1, quiet=True)
df2 = pd.read_parquet(p2)
ts2 = df2["timestamp"].to_numpy()
check("candles: the first download had a hole (exchange answered nothing once)", n_first < 1440 - 100, n_first)
check("candles: the next refresh downloads the hole again - no gap left", len(df2) == 1440 and (np.diff(ts2) == M).all(),
      len(df2))
c0 = ex2.calls
ex2.blank, ex2.blank_times = (0, 10**15), 10**9          # now a real outage: the exchange has nothing for a stretch
df_out = pd.read_parquet(p2)
df_out = df_out[(df_out.timestamp < now - 500 * M) | (df_out.timestamp >= now - 400 * M)]
df_out.to_parquet(p2, index=False)
fc.update(ex2, "Y/USD", "1m", 1, quiet=True); fc.update(ex2, "Y/USD", "1m", 1, quiet=True)
check("candles: a hole the exchange really has is asked about only once while running", ex2.calls - c0 <= 4, ex2.calls - c0)
check("candles: holes shorter than 10 candles (minutes with no trades) cost nothing",
      fc.holes(np.array([0, M, 5 * M, 6 * M]), M) == [])

# ---------- candles: unreadable file ----------
p3 = fc.file_for("fake", "Z/USD", "1m")
p3.write_bytes(b"PAR1 cut short by a power cut")
try:
    df3 = fc.update(Ex(now), "Z/USD", "1m", 1, quiet=True)
    ok = len(df3) == 1440 and len(pd.read_parquet(p3)) == 1440
except Exception as e:
    ok = repr(e)
check("candles: an unreadable candle file no longer stops that coin's candles (downloaded again)", ok is True, ok)
check("candles: ...the damaged file is kept aside in data/damaged, not deleted",
      len(list((tmp / "damaged").glob("fake_Z-USD_1m*.parquet"))) == 1)

# ---------- candles: clean rows ----------
raw = pd.DataFrame([[2 * M, 1, 2, .5, 1.5, 1], [M, 1, 2, .5, 1.5, 1], [M, 1, 2, .5, 1.6, 1], [3 * M, np.nan, 2, .5, 1, 1],
                    [4 * M + 7, 1, 2, .5, 1, 1], [5 * M, 0, 2, .5, 1, 1]], columns=fc.COLUMNS)
cl = fc.clean(raw, M)
check("candles: saved rows are one per time, in order, on the minute grid, real prices only (newest copy kept)",
      cl["timestamp"].tolist() == [M, 2 * M] and cl.loc[0, "close"] == 1.6 and cl["timestamp"].dtype == "int64",
      cl.values.tolist())

# ---------- order books ----------
H = 3_600_000
h0 = 1_797_000_000_000 - 1_797_000_000_000 % H
st = rob.HourlyStore(tmp / "orderbook" / "fake_X-USD")
hour = rob.HourlyStore.hour_of(h0 + 5) if hasattr(rob.HourlyStore, "hour_of") else None
(tmp / "orderbook" / "fake_X-USD" / f"{pd.to_datetime(h0, unit='ms').strftime('%Y-%m-%d_%H')}.parquet").write_bytes(b"PAR1 cut")
try:
    st.add(h0 + 5, 100.0, [("bid", 99.0, 1.0)])
    st.add(h0 + 2005, 100.0, [("ask", 101.0, 1.0)])
    ok = len(st.rows) == 2
except Exception as e:
    ok = repr(e)
check("order books: an unreadable file for the current hour no longer stops recording", ok is True, ok)
check("order books: ...that file is kept aside in data/damaged", len(list((tmp / "damaged" / "orderbook").rglob("*.parquet"))) == 1)
calls, real_replace = [], Path.replace
def busy_twice(self, target):
    calls.append(1)
    if len(calls) <= 2:
        raise PermissionError("file in use")
    return real_replace(self, target)
Path.replace = busy_twice
try:
    st.flush(); ok = True
except Exception as e:
    ok = repr(e)
finally:
    Path.replace = real_replace
check("order books: saving waits while Windows has the hour file open (backup zipping it)", ok is True and len(calls) == 3,
      (ok, len(calls)))

# ---------- futures ----------
class Resp:
    def __init__(s, code): s.status_code, s.text, s.headers, s.ok = code, "nope", {}, code < 400
real_get = oi.requests.get
oi.requests.get = lambda *a, **k: Resp(401)
try:
    oi.call("exchanges", "k")
    kind = None
except Exception as e:
    kind = e
finally:
    oi.requests.get = real_get
check("futures: a rejected key is its own kind of error (not Windows' 'file in use')",
      kind is not None and not isinstance(kind, PermissionError) and "rejected the key" in str(kind), type(kind).__name__)

rows = oi.rows_from("oi", dict(symbol="A", history=[{"t": 1}, {"t": 2, "c": "5"}, {"t": 3, "c": None}, {"t": 4, "c": "nan"}]))
check("futures: a malformed bar is skipped, the rest kept", rows == [(2000, "A", 5.0)], rows)

# An unreadable saved futures file: set aside with its original bytes, then downloaded again. Everything happens
# inside this test's temporary folder (open_interest.HERE points there for the block), so the file is never moved
# across drives (GitHub's Windows machines keep temp on C: and the code on D:) and nothing is written into the code
# folder's own data/. All patched module state is put back in `finally`, even if a step fails.
fut_home = tmp / "fut_home"
real_here, real_call = oi.HERE, oi.call
saved_tables = {name: dict(getattr(oi, name)) for name in ("_cache", "_stamp", "_settled")}
ok, gone, kept, refetched = None, None, [], None
t_bar = (int(time.time()) // 300 - 2) * 300                         # a finished 5-minute bar (seconds)
try:
    oi.HERE = fut_home
    bad = oi.path_for("oi", "5min", "ETH")
    bad.parent.mkdir(parents=True, exist_ok=True); bad.write_bytes(b"PAR1 cut")
    oi._cache.pop(("ETH", "oi", "5min"), None)
    try:
        df = oi.load("oi", "5min", "ETH"); ok = df.empty
    except Exception as e:
        ok = repr(e)
    gone = not bad.exists()
    kept = sorted((fut_home / "data" / "damaged").rglob("5min.*.parquet"))
    # the next update downloads the lookback again (fake Coinalyze: one bar) and saves a readable file
    oi.call = lambda path, key, n_calls=1, **params: [{"symbol": "ETHPERP", "history": [{"t": t_bar, "c": "123.5"}]}]
    try:
        n_new = oi.fetch("a-key", ["ETHPERP"], "oi", "5min", "ETH")
        again = pd.read_parquet(bad)
        refetched = (n_new, again["t"].tolist(), again["symbol"].tolist(), again["oi"].tolist())
    except Exception as e:
        refetched = repr(e)
finally:
    oi.HERE, oi.call = real_here, real_call
    for name, saved in saved_tables.items():
        getattr(oi, name).clear(); getattr(oi, name).update(saved)
check("futures: an unreadable saved file is set aside (no crash every refresh), its original bytes kept in data/damaged",
      ok is True and gone and len(kept) == 1 and kept[0].read_bytes() == b"PAR1 cut"
      and kept[0].parent == fut_home / "data" / "damaged" / "futures" / "ETH" / "open_interest", (ok, gone, kept))
check("futures: ...and is then downloaded again into a readable file",
      refetched == (1, [t_bar * 1000], ["ETHPERP"], [123.5]), refetched)

real_path = oi.path_for
oi.path_for = lambda feed, interval, coin="BTC": tmp / "fut" / coin / feed / f"{interval}.parquet"

# the worker: a save refused by Windows, and one download that keeps failing
done, saves = [], {"n": 0}
def fake_fetch(key, symbols, feed, interval, coin="BTC"):
    if (coin, feed, interval) == ("BTC", "volume", "5min"):
        raise RuntimeError("Coinalyze 500 for this one market")            # keeps failing
    if (coin, feed, interval) == ("ETH", "volume", "5min") and saves["n"] < 1:
        saves["n"] += 1
        raise PermissionError("file in use")                               # the backup had the file open
    done.append((coin, feed, interval))
    return 1
saved_state = (oi.read_key, oi.pick_symbols, oi.fetch, oi.say, dict(oi.STATUS))
oi.read_key = lambda: "a-key"
oi.pick_symbols = lambda key, coins=None: {c: [(f"{c}PERP", "Binance")] for c in ("BTC", "ETH", "SOL", "ZEC")}
oi.fetch = fake_fetch
oi.say = lambda *a, **k: None
threading.Thread(target=oi.worker, daemon=True).start()
time.sleep(6)
state = oi.STATUS["state"]
oi.read_key = lambda: ""                                   # park the worker ("no key")
time.sleep(3.5)
oi.read_key, oi.pick_symbols, oi.fetch, oi.say = saved_state[:4]
check("futures: a 'file in use' error while saving isn't taken for a bad key", state != "bad_key", state)
check("futures: one download that keeps failing doesn't hold up the others",
      saves["n"] == 1 and ("SOL", "volume", "5min") in done and ("BTC", "oi", "5min") in done and ("ZEC", "oi", "1hour") in done,
      len(done))
oi.STATUS.clear(); oi.STATUS.update(saved_state[4])
oi.path_for = real_path

# ---------- backups (a mirror of data/, only new or changed files copied) ----------
import os
BK_LIVE = _setup.synthetic_live_folder()               # backups run only in a live folder: a synthetic one (fake probe)
BK_GUARD = dict(here=BK_LIVE, probe=_setup.FakeProbe.make())
data = tmp / "bk" / "data"; (data / "paper").mkdir(parents=True)
(data / "paper" / "a.json").write_text("{}"); (data / "x.parquet").write_bytes(b"abc" * 1000)
out, cloud = tmp / "bk" / "backups", tmp / "bk" / "cloud"
mir = cloud / bk.CLOUD_FOLDER / bk.MIRROR
mir.mkdir(parents=True)
left = mir / "x.parquet.999.part"; left.write_bytes(b"x" * 1000)
os.utime(left, (time.time() - 7200, time.time() - 7200))
fresh = mir / "y.parquet.998.part"; fresh.write_bytes(b"x")                # a copy being written right now
s1 = bk.make_backup(data=data, out=out, cloud=cloud, status_file=tmp / "bk" / "st.json", say=lambda *a: None, **BK_GUARD)
check("backups: a half-copied file left by a shutdown is cleared", s1["ok"] and not left.exists(), s1)
check("backups: ...but never one that's still being written", fresh.exists())
fresh.unlink()
(data / "x.parquet").write_bytes(b"abcd" * 1000); os.utime(data / "x.parquet", (time.time() + 5, time.time() + 5))
res = []
th = [threading.Thread(target=lambda: res.append(bk.make_backup(data=data, out=out, cloud=cloud, status_file=tmp / "bk" / "st.json",
                                                                 say=lambda *a: None, **BK_GUARD))) for _ in range(2)]
[t.start() for t in th]; [t.join() for t in th]
check("backups: two at once (button + daily) take turns: both fine, the file copied once",
      all(r["ok"] for r in res) and sorted(r["copied"] for r in res) == [0, 1] and (mir / "x.parquet").read_bytes() == b"abcd" * 1000,
      [(r["ok"], r["copied"]) for r in res])
real_copy = bk.shutil.copyfile
def short_copy(src, dst):
    Path(dst).write_bytes(Path(src).read_bytes()[:10])                      # a copy that came out cut short
bk.shutil.copyfile = short_copy
(data / "x.parquet").write_bytes(b"efgh" * 1000); os.utime(data / "x.parquet", (time.time() + 10, time.time() + 10))
s3 = bk.make_backup(data=data, out=out, cloud=cloud, status_file=tmp / "bk" / "st.json", say=lambda *a: None, **BK_GUARD)
bk.shutil.copyfile = real_copy
check("backups: a copy that comes out the wrong size is never swapped in (old copy kept, no .part left)",
      s3["skipped"] == 1 and (mir / "x.parquet").read_bytes() == b"abcd" * 1000 and not list(mir.rglob("*.part")), s3)

# ---------- data check: futures file contents ----------
dd = tmp / "dc"; (dd / "open_interest").mkdir(parents=True)
pd.DataFrame({"t": [0, 0, 300_000, 300_007], "symbol": ["A", "A", "A", "A"], "oi": [1.0, 1.0, np.nan, 2.0]}).to_parquet(
    dd / "open_interest" / "5min.parquet", index=False)
found = D.check_futures_files(dd)
txt = " | ".join(i["text"] for i in found)
check("data check: repeated, blank and off-grid rows inside futures files are reported",
      "repeated row" in txt and "blank or impossible" in txt and "not on the 5min grid" in txt, txt)

print(f"\n{sum(R)}/{len(R)} passed")
