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
  backups     half-written backups left by a shutdown are cleared; two backups in the same minute don't share a file;
              every backup is re-read and checked before it counts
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

real_path = oi.path_for
oi.path_for = lambda feed, interval, coin="BTC": tmp / "fut" / coin / feed / f"{interval}.parquet"
bad = oi.path_for("oi", "5min", "ETH"); bad.parent.mkdir(parents=True, exist_ok=True); bad.write_bytes(b"PAR1 cut")
oi._cache.pop(("ETH", "oi", "5min"), None)
try:
    df = oi.load("oi", "5min", "ETH"); ok = df.empty
except Exception as e:
    ok = repr(e)
check("futures: an unreadable saved file is set aside and downloaded again (no crash every refresh)",
      ok is True and not bad.exists(), ok)
oi._cache.pop(("ETH", "oi", "5min"), None)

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

# ---------- backups ----------
data = tmp / "bk" / "data"; (data / "paper").mkdir(parents=True)
(data / "paper" / "a.json").write_text("{}"); (data / "x.parquet").write_bytes(b"abc" * 1000)
out, cloud = tmp / "bk" / "backups", tmp / "bk" / "cloud"
out.mkdir()
left = out / "data-2026-01-01_0000.zip.part"; left.write_bytes(b"x" * 1000)
import os
os.utime(left, (time.time() - 7200, time.time() - 7200))
fresh = out / "data-2026-01-01_0001.zip.part"; fresh.write_bytes(b"x")       # a backup being written right now
s1 = bk.make_backup(data=data, out=out, cloud=cloud, status_file=tmp / "bk" / "st.json", say=lambda *a: None)
s2 = bk.make_backup(data=data, out=out, cloud=cloud, status_file=tmp / "bk" / "st.json", say=lambda *a: None)
check("backups: a half-written backup left by a shutdown is cleared", not left.exists())
check("backups: ...but never one that's still being written", fresh.exists())
check("backups: two backups in the same minute are two files", s1["ok"] and s2["ok"] and s1["file"] != s2["file"]
      and len(list(out.glob("data-*.zip"))) == 2, (s1.get("file"), s2.get("file")))
check("backups: both copied to the cloud folder in full", len(list((cloud / bk.CLOUD_FOLDER).glob("data-*.zip"))) == 2)
broken = tmp / "bk" / "broken.zip"
with zipfile.ZipFile(broken, "w", compression=zipfile.ZIP_STORED) as z:
    z.writestr("data/a.txt", "abc" * 1000); z.writestr("data/b.txt", "xyz")
b = bytearray(broken.read_bytes()); i = b.find(b"abcabc"); b[i + 10] = ord("Q"); broken.write_bytes(bytes(b))
try:
    bk._verify(broken, 2); caught = False
except Exception:
    caught = True
check("backups: a zip that doesn't match its checksums is caught before it counts", caught)
real_write = zipfile.ZipFile.write
zipfile.ZipFile.write = lambda self, *a, **k: None            # a zip that silently came out empty
s3 = bk.make_backup(data=data, out=out, cloud=False, status_file=tmp / "bk" / "st3.json", say=lambda *a: None)
zipfile.ZipFile.write = real_write
check("backups: a backup missing files is reported as failed, and no broken zip is left",
      not s3["ok"] and not list(out.glob(f"*.{os.getpid()}.part")), (s3.get("ok"), s3.get("error")))

# ---------- data check: futures file contents ----------
dd = tmp / "dc"; (dd / "open_interest").mkdir(parents=True)
pd.DataFrame({"t": [0, 0, 300_000, 300_007], "symbol": ["A", "A", "A", "A"], "oi": [1.0, 1.0, np.nan, 2.0]}).to_parquet(
    dd / "open_interest" / "5min.parquet", index=False)
found = D.check_futures_files(dd)
txt = " | ".join(i["text"] for i in found)
check("data check: repeated, blank and off-grid rows inside futures files are reported",
      "repeated row" in txt and "blank or impossible" in txt and "not on the 5min grid" in txt, txt)

print(f"\n{sum(R)}/{len(R)} passed")
