"""Efficiency clean-up: the faster ways of doing things must give exactly the same results as the old ways.
- Candles: building the forming 15m/1h/4h/daily/weekly candle every 2s, and combining candles (resample).
- Saved candle files: read from memory when unchanged, and not rewritten when nothing changed."""
import os, time, tempfile; from pathlib import Path; import _setup
import numpy as np, pandas as pd
import fetch_candles as fc
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
def same(a, b):
    try:
        pd.testing.assert_frame_equal(a.reset_index(drop=True), b.reset_index(drop=True), check_dtype=True); return True
    except AssertionError as e:
        print(e); return False

# ---- the old (slow) versions, kept here word for word to compare against ----
def old_resample(base, tf_ms):
    df = base.copy()
    off = fc.MONDAY_OFFSET if tf_ms == fc.WEEK_MS else 0
    df["bucket"] = (df["timestamp"] - off) // tf_ms * tf_ms + off
    out = df.groupby("bucket").agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                   close=("close", "last"), volume=("volume", "sum")).reset_index()
    return out.rename(columns={"bucket": "timestamp"})[fc.COLUMNS]
def old_with_live(exchange, symbol, frames, live_rows):
    live = pd.DataFrame(live_rows, columns=fc.COLUMNS)
    base = frames.get("1m")
    m1 = pd.concat([d for d in (base, live) if d is not None and len(d)]) if (len(live) or (base is not None and len(base))) \
        else pd.DataFrame(columns=fc.COLUMNS)
    if len(m1):
        m1 = m1.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    shown = {}
    for tf, df in frames.items():
        if tf == "1m":
            shown[tf] = m1; continue
        tf_ms = exchange.parse_timeframe(tf) * 1000
        start = int(df["timestamp"].max()) + tf_ms if df is not None and len(df) else 0
        recent = m1[m1["timestamp"] >= start] if len(m1) else m1
        if not len(recent):
            shown[tf] = df; continue
        forming = old_resample(recent, tf_ms)
        parts = [d for d in (df, forming) if d is not None and len(d)]
        shown[tf] = pd.concat(parts).drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    return shown

class Ex:
    id = "fakeex"
    TF = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
    def __init__(self, now): self.now = now
    def parse_timeframe(self, tf): return self.TF[tf]
    def milliseconds(self): return self.now

M1 = 60_000
rng = np.random.default_rng(5)
def candles(n, start, ms, int_vol=False):
    c = 100 + np.cumsum(rng.normal(0, 0.3, n)); o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) + rng.random(n); l = np.minimum(o, c) - rng.random(n)
    v = rng.integers(1, 50, n) if int_vol else rng.random(n) * 10
    return pd.DataFrame(dict(timestamp=start + np.arange(n, dtype="int64") * ms, open=o, high=h, low=l, close=c, volume=v))

# ---- resample ----
T0 = 1_796_000_000_000 - 1_796_000_000_000 % (7 * 86_400_000)
base = candles(5000, T0 + 7 * M1, M1)
ok = all(same(fc.resample(base, ms), old_resample(base, ms)) for ms in (5 * M1, 15 * M1, 60 * M1, 240 * M1, 86_400_000, fc.WEEK_MS))
check("resample: same candles as before for 5m, 15m, 1h, 4h, daily and weekly", ok)
iv = candles(300, T0, M1, int_vol=True)
check("resample: whole-number volumes stay whole numbers (same types as before)", same(fc.resample(iv, 15 * M1), old_resample(iv, 15 * M1)))
messy = pd.concat([base.iloc[100:200], base.iloc[50:150]])           # out of order + repeats -> the old way is used
check("resample: out-of-order / repeated candles still give the old answer", same(fc.resample(messy, 15 * M1), old_resample(messy, 15 * M1)))
nan = base.iloc[:200].copy(); nan.loc[nan.index[7], "high"] = np.nan
check("resample: a missing value still gives the old answer", same(fc.resample(nan, 15 * M1), old_resample(nan, 15 * M1)))

# ---- the forming candle (every 2 seconds) ----
now = T0 + 6 * 86_400_000 + 37 * M1 + 20_000
ex = Ex(now)
m1 = candles(7 * 1440, now - now % M1 - 7 * 1440 * M1, M1)
m1 = m1[m1.timestamp + M1 <= now].reset_index(drop=True)
frames = {"1m": m1}
for tf in ("5m", "15m", "1h", "4h", "1d", "1w"):
    ms = ex.parse_timeframe(tf) * 1000
    r = old_resample(m1, ms); frames[tf] = r[r.timestamp + ms <= now].reset_index(drop=True)
def run(frames, live_rows):
    fc.ohlcv = lambda *a, **k: live_rows
    new = fc.with_live_candle(ex, "X", frames)
    old = old_with_live(ex, "X", frames, live_rows)
    return all(same(new[tf], old[tf]) for tf in frames) and list(new) == list(old)
last = int(m1.timestamp.iloc[-1])
lv = lambda ts: [[t, 1.0 + k, 2.0 + k, 0.5, 1.5, 3.0] for k, t in enumerate(ts)]
check("forming candle: normal case (last 2 saved minutes revised + the one forming)", run(frames, lv([last - M1, last, last + M1])))
check("forming candle: nothing new from the exchange", run(frames, []))
check("forming candle: live minutes with a gap", run(frames, lv([last - 3 * M1, last + M1, last + 2 * M1])))
check("forming candle: live skips a minute the saved file has (old way used)", run(frames, lv([last - 2 * M1, last])))
f2 = dict(frames); f2["4h"] = pd.concat([frames["4h"], frames["4h"].tail(2)])
check("forming candle: a repeated saved candle still matches the old answer", run(f2, lv([last, last + M1])))
f3 = dict(frames); f3["1d"] = None
check("forming candle: a timeframe with no saved candles", run(f3, lv([last, last + M1])))
check("forming candle: no 1m history yet", run({"1m": None, "5m": frames["5m"]}, lv([last, last + M1])))
fc.ohlcv = lambda *a, **k: lv([last - M1, last, last + M1])
big = dict(frames); big["5m"] = candles(150_000, T0 - 150_000 * 5 * M1, 5 * M1)
big["5m"] = big["5m"][big["5m"].timestamp + 5 * M1 <= now]
t = time.perf_counter(); [fc.with_live_candle(ex, "X", big) for _ in range(20)]; fast = (time.perf_counter() - t) / 20
t = time.perf_counter(); [old_with_live(ex, "X", big, lv([last - M1, last, last + M1])) for _ in range(20)]; slow = (time.perf_counter() - t) / 20
check("forming candle: at least 2x faster with long history (about 3-4x on a normal PC)", slow / fast >= 2, f"old {slow * 1000:.1f} ms -> new {fast * 1000:.1f} ms")

# ---- saved candle files ----
tmp = Path(tempfile.mkdtemp()); fc.DATA_DIR = tmp
p = tmp / "x.parquet"
df = candles(500, T0, M1)
fc.save_parquet(df, p)
a = fc.read_saved(p)
check("read: first read comes from disk, same candles", same(a, df))
a.loc[0, "close"] = -1                                    # someone changing their copy must not change the memory copy
check("read: unchanged file comes from memory, and it's a separate copy", same(fc.read_saved(p), df))
st = p.stat().st_mtime_ns
time.sleep(0.02)
check("save: nothing changed -> the file isn't rewritten", fc.save_if_changed(df.copy(), p, fc.read_saved(p)) is False and p.stat().st_mtime_ns == st)
df2 = df.copy(); df2.loc[499, "close"] += 1
check("save: a revised candle -> the file is rewritten", fc.save_if_changed(df2, p, fc.read_saved(p)) is True and same(pd.read_parquet(p), df2))
other = candles(10, T0, M1); time.sleep(0.02); other.to_parquet(p, index=False)   # changed by something else
check("read: a file changed by something else is read again from disk", same(fc.read_saved(p), other))
p.unlink()
check("read: a deleted file reads as missing", fc.read_saved(p) is None)

# ---- Patterns (which conditions win): faster grouping, same numbers ----
import math, random, threading, journal as J, trade_brain as TB, strategy as S
def old_group_stats(g, split_t):
    n = len(g); rs = [z["r"] for z in g]; avg = sum(rs) / n
    sd = math.sqrt(sum((r - avg) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    half = J.PATTERN_Z * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (avg - half, avg + half) if half is not None else (None, None)
    old = [z["r"] for z in g if z["t"] < split_t]; new = [z["r"] for z in g if z["t"] >= split_t]
    o_avg = sum(old) / len(old) if old else None; n_avg = sum(new) / len(new) if new else None
    if n < J.PATTERN_MIN: verdict, label = "few", f"too few to tell ({n} of {J.PATTERN_MIN})"
    elif lo is not None and lo > 0: verdict, label = "take", "wins beyond luck"
    elif hi is not None and hi < 0: verdict, label = "avoid", "loses beyond luck"
    else: verdict, label = "unclear", "can't tell from break-even yet"
    if verdict in ("take", "avoid"):
        sign = 1 if verdict == "take" else -1
        if o_avg is None or n_avg is None or o_avg * sign <= 0 or n_avg * sign <= 0:
            verdict, label = "unclear", label + ", but not in both halves of the time - could be one lucky spell"
    return dict(n=n, real=sum(not z["shadow"] for z in g), shadow=sum(z["shadow"] for z in g),
                win_rate=sum(r > 0 for r in rs) / n * 100, avg_r=avg, lo=lo, hi=hi, older_avg=o_avg, newer_avg=n_avg, verdict=verdict, label=label)
def old_pattern_report(rows):
    if not rows: return dict(n=0, real=0, shadow=0, features=[], take=[], avoid=[])
    split_t = rows[len(rows) // 2]["t"]
    out = dict(overall=old_group_stats(rows, split_t), n=len(rows), real=sum(not z["shadow"] for z in rows),
               shadow=sum(z["shadow"] for z in rows), first=rows[0]["t"], last=rows[-1]["t"], features=[], take=[], avoid=[])
    for key, title, about, bucket in J.PATTERN_FEATURES:
        groups = {}
        for z in rows:
            name = bucket(z.get(key) if key in ("coin", "setup", "side") else z["f"].get(key))
            if name is not None: groups.setdefault(name, []).append(z)
        if not groups: continue
        order = getattr(bucket, "order", None) or sorted(groups)
        names = [n for n in order if n in groups] + sorted(n for n in groups if n not in order)
        gs = []
        for name in names:
            st = old_group_stats(groups[name], split_t); st["name"] = name; gs.append(st)
            if st["verdict"] in ("take", "avoid") and len(names) > 1:
                out[st["verdict"]].append(dict(feature=title, group=name, n=st["n"], avg_r=st["avg_r"], win_rate=st["win_rate"]))
        out["features"].append(dict(key=key, title=title, about=about, groups=gs, covered=sum(g["n"] for g in gs)))
    out["take"].sort(key=lambda g: -g["avg_r"]); out["avoid"].sort(key=lambda g: g["avg_r"])
    return out
random.seed(3)
def feats(bias=0.0):
    f = dict(rsi5_against=random.uniform(10, 90), delta_strength=random.gauss(0.8, 1), move_1h_atr1h=random.gauss(0, 1), stop_atr1h=random.uniform(0.2, 3),
             volume_ratio=random.uniform(0.3, 4), volatility=random.uniform(0.5, 2), candle_body=random.random(), rsi15_margin=random.uniform(1, 3),
             rsi15_extreme=random.uniform(40, 95), rr=random.uniform(1.5, 3), trend=random.choice(["with", "against", "unclear", None]),
             level=random.choice(["15m high", "1h low", "zone"]), mode=random.choice(["trending", "range"]), hour_utc=random.randrange(24),
             weekend=random.random() < 0.3, funding_side=random.gauss(0, 0.01))
    for k in list(f):
        if random.random() < 0.05: f.pop(k)
    return f
def row(k):
    f = feats(); good = f.get("trend") == "with"
    return dict(f=f, r=(random.choice([1.9, 1.9, -1.0]) if good else random.choice([1.9, -1.0, -1.0, random.gauss(0, .4)])),
                t=T0 + k * 300_000 + random.randrange(9), shadow=random.random() < 0.7, coin=random.choice(["BTC", "ETH", "SOL", "ZEC"]),
                setup=random.choice(["REVERSAL", "CONTINUATION"]), side=random.choice(["long", "short"]))
ok = True
for n in (0, 1, 7, 40, 500, 3000):
    rows = sorted([row(k) for k in range(n)], key=lambda z: z["t"])
    ok &= J.pattern_report(rows) == old_pattern_report(rows) and J.pattern_report(rows) == old_pattern_report(rows)   # 2nd time: from the cache
rows = sorted([row(k) for k in range(3000)], key=lambda z: z["t"])
rep = J.pattern_report(rows)
check("patterns: exactly the same report as before (sizes 0 to 3000, asked twice)", ok)
check("patterns: the test data does produce proven groups (so the check means something)", len(rep["take"]) + len(rep["avoid"]) > 0, (len(rep["take"]), len(rep["avoid"])))

# ---- brains: remembering each past setup's numbers gives the same brain as working everything out again ----
def shadow(k):
    f = feats(); good = f.get("trend") == "with"
    res = random.choice(["target", "target", "stop"]) if good else random.choice(["target", "stop", "stop", "time"])
    return dict(coin=random.choice(["BTC", "ETH", "SOL", "ZEC"]), setup=random.choice(["REVERSAL", "CONTINUATION"]), side=random.choice(["long", "short"]),
                time=T0 + k * 300_000, start=T0 + k * 300_000, entry=100.0, stop=99.0, target=102.0, skip="x", features=f, rr=2.0,
                skip_kind=random.choice(["taken", "max_open"]), result=res, r={"target": 1.9, "stop": -1.0, "time": random.gauss(0, .4)}[res],
                exit_time=T0 + k * 300_000 + random.randrange(1, 30) * 300_000, best=random.uniform(0, 2.5), worst=random.uniform(0, 1))
class Mem:
    def __init__(self, rows): self.done = rows
    def finished(self): return [x for x in self.done if x.get("r") is not None]
mem = Mem([shadow(k) for k in range(400)])
br = TB.Brain(mem, dict(S.CONFIG))
NOW = T0 + 1000 * 300_000
br.refresh(NOW)
mem.done += [shadow(400 + k) for k in range(25)]; br.refresh(NOW)          # grows: only the new ones are worked out
mem.done = mem.done[30:]; br.refresh(NOW)                                   # oldest trimmed
fresh = TB.Brain(Mem(list(mem.done)), dict(S.CONFIG)); fresh.refresh(NOW)
eq = lambda a, b: np.array_equal(a, b, equal_nan=True) if isinstance(a, np.ndarray) and a.dtype.kind == "f" else np.array_equal(a, b)
same_arrays = all(eq(getattr(br, k), getattr(fresh, k)) for k in ("X", "mu", "sd", "w", "r", "res", "risk", "best_r", "worst_r", "rr0", "cost_r", "t"))
check("brain: after growing and trimming, the same numbers as a brain built from scratch", same_arrays and br.cats == fresh.cats and br.report == fresh.report)
qs = [(random.choice(["BTC", "ETH"]), random.choice(["REVERSAL", "CONTINUATION"]), random.choice(["long", "short"]), feats()) for _ in range(40)]
def old_similar(b, coin, setup, side, f, k=TB.K):
    n = len(b.rows)
    q = (np.array([TB._num(f.get(c)) for c in TB.NUMERIC], dtype=float) - b.mu) / b.sd
    diff = b.X - q; both = np.isfinite(diff)
    d = np.sqrt(np.where(both, diff * diff, 0.0).sum(axis=1) / np.maximum(both.sum(axis=1), 1)) + np.where(both.sum(axis=1) == 0, 3.0, 0.0)
    mine = b._cat_of(dict(coin=coin, setup=setup, side=side), f)
    for key, wt in TB.CATEGORIC:
        v = mine.get(key)
        if v is None: continue
        d = d + wt * np.array([c.get(key) != v for c in b.cats], dtype=float)
    return np.argsort(d, kind="stable")[:min(k, n)]
check("brain: 'most similar past setups' picks exactly the same ones as the old one-by-one way",
      all(np.array_equal(br.similar(*q), old_similar(br, *q)) for q in qs))
check("brain: same estimates as a brain built from scratch", all(br.estimate(*q[:3], q[3], NOW) == fresh.estimate(*q[:3], q[3], NOW) for q in qs))
t = time.perf_counter(); [br.refresh(NOW) for _ in range(50)]; idle = (time.perf_counter() - t) / 50
check("brain: checking for news when nothing changed is near-instant", idle < 0.002, f"{idle * 1000:.2f} ms")

# ---- the bot panel doesn't freeze while a bot is busy thinking ----
import tempfile as _tf
import terminal as T
T.HERE = Path(_tf.mkdtemp())
bot = T.PaperBot("bx", "Test", S, S.CONFIG, ("REVERSAL",), "t_account.json", needs_futures=False)
first = bot.snapshot("BTC", True)
hold = threading.Event(); done = threading.Event()
def busy():
    with bot.lock:
        hold.set(); done.wait(5)
th = threading.Thread(target=busy); th.start(); hold.wait()
t = time.perf_counter(); snap = bot.snapshot("BTC", True); waited = time.perf_counter() - t
done.set(); th.join()
check("panel: while the bot is busy, it shows the last numbers within a moment (no waiting for the bot; 8 busy bots stay well under a second)", waited < 0.08 and snap == first, f"{waited:.2f}s")
check("panel: once the bot is free, fresh numbers again", bot.snapshot("BTC", True)["key"] == "bx")
src = (_setup.ROOT / "terminal.py").read_text()
jd = src[src.index("def journal_data"):src.index("def trade_detail")]
check("dashboard: every bot's decisions are gathered once, not once per bot", "    decisions = []" in jd and jd.count("b.decisions.finished()") == 1)
print(f"\n{sum(R)}/{len(R)} passed")
