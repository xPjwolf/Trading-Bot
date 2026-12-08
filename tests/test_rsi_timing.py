import sys; import _setup
import numpy as np, pandas as pd, rsi_timing as RT, strategy as S
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M15 = 900_000
T0 = 1_790_000_000_000 - 1_790_000_000_000 % 86_400_000

def bars_from_closes(closes, t0=T0, noise=None, rng=None):
    rng = rng or np.random.default_rng(1)
    c = np.asarray(closes, float); o = np.r_[c[0], c[:-1]]
    w = noise if noise is not None else np.abs(rng.normal(0, 0.0008, len(c))) * c
    return pd.DataFrame(dict(timestamp=t0 + np.arange(len(c)) * M15, open=o, high=np.maximum(o, c) + w,
                             low=np.minimum(o, c) - w, close=c, volume=1.0))

def resample(df, ms):
    g = df.groupby(df.timestamp // ms * ms)
    return pd.DataFrame(dict(timestamp=g.timestamp.first() // ms * ms, open=g.open.first(), high=g.high.max(),
                             low=g.low.min(), close=g.close.last(), volume=g.volume.sum())).reset_index(drop=True)

def frames(c15, upto=None):
    if upto is not None:
        c15 = c15[c15.timestamp + M15 <= upto]
    f = {"15m": c15}
    for tf, ms in (("30m", 2 * M15), ("1h", 4 * M15), ("4h", 16 * M15)):
        r = resample(c15, ms)
        f[tf] = r[r.timestamp + ms <= (upto if upto is not None else c15.timestamp.iloc[-1] + M15)]
    return f

def random_walk(n, seed, vol=0.0025, p0=90000, drift=0.0):
    rng = np.random.default_rng(seed)
    return p0 * np.exp(np.cumsum(rng.normal(drift, vol, n)))

# ---------- 1. reversal detection on a planted zig-zag ----------
zz = []
p = 90000
for leg in range(40):
    up = leg % 2 == 0
    for k in range(30):
        p *= (1.004 if up else 0.996) * (1 + 0.0015 * np.sin(k * 1.7)); zz.append(p)
c = bars_from_closes(zz)
d = RT.TFData(c, "15m", RT.CFG)
tops = [s for s in d.samples if s["kind"] == "high"]; bots = [s for s in d.samples if s["kind"] == "low"]
check("detect: finds the planted tops and bottoms", len(tops) >= 15 and len(bots) >= 15, (len(tops), len(bots)))
check("detect: every sample confirmed only after its swing, speed > 0",
      all(s["confirmed"] > s["swing_t"] and s["speed"] > 0 for s in d.samples))

# ---------- 2. no look-ahead: learning at time t from full data == from data cut at t ----------
rw = bars_from_closes(random_walk(6000, 7))
full = RT.RsiTiming(frames(rw))
ok_all = True; detail = []
for frac in (0.4, 0.6, 0.85):
    t = int(rw.timestamp.iloc[int(len(rw) * frac)]) + M15
    cut = RT.RsiTiming(frames(rw, upto=t))
    a, b = full.requirement("15m", t, RT.session_of(t)), cut.requirement("15m", t, RT.session_of(t))
    ra, rb = full.range_at(t), cut.range_at(t)
    ca, cb = full.check(t, "short"), cut.check(t, "short")
    same = a == b and ra == rb and ca == cb and full.range_factor(t) == cut.range_factor(t)
    ok_all &= same; detail.append((round(a["speed"], 3) if a else None, a["n"] if a else 0))
check("no look-ahead: requirement, range state and gate identical with future data removed", ok_all, detail)

# ---------- 3. keeps learning as swings form ----------
ts = [int(rw.timestamp.iloc[k]) for k in (1500, 3000, 4500, 5999)]
ns = [len(full.tfs["15m"].known(t, 10**9)) for t in ts]
check("learning: sample count grows over time", ns == sorted(ns) and ns[-1] > ns[0], ns)
check("learning: all four timeframes produce samples", all(len(full.tfs[tf].samples) > 10 for tf in ("15m", "30m", "1h", "4h")),
      {tf: len(full.tfs[tf].samples) for tf in full.tfs})

# ---------- 4. gate: fast RSI turn passes, slow drift blocked ----------
base_closes = list(random_walk(3000, 11))
def ending(kind):
    p = base_closes[-1]; out = []
    for k in range(20): p *= 1.006; out.append(p)                  # strong rally -> RSI high
    if kind == "fast":
        for k in range(3): p *= 0.988; out.append(p)               # sharp drop -> RSI falls fast
    else:
        for k in range(3): p *= 0.9995; out.append(p)              # tiny drift -> RSI barely moves
    return out
res = {}
for kind in ("fast", "slow"):
    cc = bars_from_closes(base_closes + ending(kind))
    tm = RT.RsiTiming(frames(cc)); t = int(cc.timestamp.iloc[-1]) + M15
    res[kind] = tm.check(t, "short")
check("gate: sharp RSI turn at a high -> short allowed", res["fast"][0], res["fast"][1].get("15m_rsi"))
check("gate: slow RSI drift -> short blocked", not res["slow"][0], res["slow"][1].get("15m_rsi"))
check("gate: wrong direction (long into the sharp drop) blocked",
      not RT.RsiTiming(frames(bars_from_closes(base_closes + ending("fast")))).check(
          int(T0 + (len(base_closes) + 22) * M15) + M15, "long")[0])

# ---------- 5. range detection ----------
rng_ = np.random.default_rng(5)
trend = list(random_walk(1200, 21, drift=0.0015, vol=0.002))
p = trend[-1]
box = [p * (1 + 0.003 * np.sin(k / 2.3) + rng_.normal(0, 0.0004)) for k in range(48)]   # 12h tight chop
cc = bars_from_closes(trend + box, noise=np.full(1248, 15.0))
tm = RT.RsiTiming(frames(cc))
t_of = lambda k: int(cc.timestamp.iloc[k]) + M15
first_on = next((k for k in range(1200, 1248) if tm.range_at(t_of(k))), None)
check("range: not active while trending", tm.range_at(t_of(1150)) is None)
check("range: switches on after ~6h boxed in (not instantly)", first_on is not None and 1200 + 20 <= first_on <= 1200 + 30,
      (first_on - 1200) / 4 if first_on else None)
top = tm.range_at(t_of(1247))["top"]
wick = cc.copy(); wick.loc[len(wick)] = [int(cc.timestamp.iloc[-1]) + M15, box[-1], top * 1.01, box[-1] - 10, box[-1], 1.0]   # wick out, close in
tw = RT.RsiTiming(frames(wick))
check("range: a wick outside the box does NOT end range mode", tw.range_at(int(wick.timestamp.iloc[-1]) + M15) is not None)
brk = cc.copy(); brk.loc[len(brk)] = [int(cc.timestamp.iloc[-1]) + M15, box[-1], top * 1.012, box[-1], top * 1.01, 1.0]      # close outside
tb = RT.RsiTiming(frames(brk))
check("range: a 15m close beyond the box ends range mode", tb.range_at(int(brk.timestamp.iloc[-1]) + M15) is None)

# ---------- 6. range mode lowers the requirement to the factor ----------
tm2 = RT.RsiTiming(frames(bars_from_closes(base_closes + ending("fast"))), cfg=dict(range_factor_learn=False, range_factor=0.7))
t = int(T0 + (len(base_closes) + 22) * M15) + M15
req = tm2.requirement("15m", t, RT.session_of(t))
cur = tm2.current_speed("15m", t, "short", req["lookback"])
# make the turn look "between 70% and 100% of normal" by scaling the requirement test directly
tm2.requirement = lambda tf, tt, s=None: dict(req, speed=cur["speed"] / 0.85)
tm2.range_at = lambda tt: None
normal = tm2.check(t, "short")[0]
tm2.range_at = lambda tt: dict(top=1, bot=0, since=0)
ranged = tm2.check(t, "short")[0]
check("range factor: a turn at 85% of normal is blocked normally but allowed in range mode (70%)", (normal, ranged) == (False, True))
lf, src = full.range_factor(int(rw.timestamp.iloc[-1]) + M15)
check("range factor: learned value stays inside 50-90%", 0.5 <= lf <= 0.9, (round(lf, 2), src))

# ---------- 7. Bot integration: gate filters Bot 1 signals and records why ----------
class FakeTiming:
    def __init__(self, allow): self.allow = allow
    def check(self, t, side, price=None): return self.allow, {"mode": "normal", "15m_rsi": "test"}
    def wait_window(self, t): return 0
import importlib.util
spec = importlib.util.spec_from_file_location("ts", str(_setup.ROOT / "tests" / "test_strategy.py"))
src = open(str(_setup.ROOT / "tests" / "test_strategy.py")).read().split("sig, ah, close = sweep_case()")[0]
ns_ = {}; exec(src.replace("ctx=S.Context(", "ctx=S.Context(timing=TIMING, ").replace("from __future__", "#"), ns_ | {"TIMING": None}) if False else None
g = {}; exec(src, g)
orig = S.Context.__init__
for allow in (True, False):
    def patched(self, *a, _allow=allow, **k):
        orig(self, *a, **k); self.timing = FakeTiming(_allow)
    S.Context.__init__ = patched
    sig, _, _ = g["sweep_case"]()
    S.Context.__init__ = orig
    if allow: check("bot: gate allows -> Bot 1's textbook sweep still fires, reasons attached", len(sig) == 1 and sig[0].reasons.get("mode") == "normal")
    else: check("bot: gate refuses -> signal removed", len(sig) == 0)

# ---------- 8. null control: on pure noise the gate must not predict direction ----------
big = bars_from_closes(random_walk(20000, 99))
tmb = RT.RsiTiming(frames(big))
rs = np.random.default_rng(0); passed, failed = [], []
cl = big.close.to_numpy()
for _ in range(3000):
    k = int(rs.integers(2000, 19900)); side = "short" if rs.random() < .5 else "long"
    ok, _ = tmb.check(int(big.timestamp.iloc[k]) + M15 + 5 * 60_000, side, price=float(cl[k + 1]))   # live price = next close
    fwd = (cl[k + 9] / cl[k + 1] - 1) * (-1 if side == "short" else 1) * 1e4     # bps over next 2h, in trade direction
    (passed if ok else failed).append(fwd)
pm, fm = np.mean(passed), np.mean(failed)
se = np.std(passed) / np.sqrt(len(passed))
check("null control: on a random walk, gate-approved entries have no real edge", abs(pm) < 3 * se,
      f"approved {len(passed)} avg {pm:+.1f}bps (±{se:.1f}) vs blocked {fm:+.1f}bps")

# ---------- 9. forming 15m candle: catches a turn that finished candles can't see yet ----------
p = base_closes[-1]; rally = []
for k in range(20): p *= 1.006; rally.append(p)           # rally into the high; last finished 15m candle = RSI peak
cc = bars_from_closes(base_closes + rally)
tmf = RT.RsiTiming(frames(cc)); t_now = int(cc.timestamp.iloc[-1]) + M15 + 10 * 60_000   # 10 minutes into the next 15m candle
closed_only = tmf.check(t_now, "short")
live_drop = tmf.check(t_now, "short", price=rally[-1] * 0.985)   # sharp 5m rejection inside the forming candle
live_flat = tmf.check(t_now, "short", price=rally[-1] * 0.9998)
check("live: finished candles alone see no turn yet at the rejection", not closed_only[0], closed_only[1].get("15m_rsi"))
check("live: sharp drop in the forming 15m candle -> short allowed", live_drop[0], live_drop[1].get("15m_rsi"))
check("live: flat forming candle -> still blocked", not live_flat[0], live_flat[1].get("15m_rsi"))
t = int(rw.timestamp.iloc[int(len(rw) * .7)]) + M15 + 5 * 60_000
px = float(rw.close.iloc[int(len(rw) * .7)] * 0.997)
check("no look-ahead (live price): full data vs data cut at t give the same decision",
      full.check(t, "short", px) == RT.RsiTiming(frames(rw, upto=t)).check(t, "short", px))

# ---------- 10. waiting for the RSI turn (arming) ----------
M5 = 300_000
class StubTiming:
    def __init__(self, pass_from=None, window=30 * 60_000): self.pass_from, self.window = pass_from, window
    def wait_window(self, t): return self.window
    def check(self, t, side, price=None):
        ok = self.pass_from is not None and t >= self.pass_from
        return ok, {"mode": "normal", "15m_rsi": "stub " + ("pass" if ok else "fail")}
def flat_ctx(prices, timing):
    n = len(prices); t = T0 + np.arange(n) * M5; pr = np.asarray(prices, float)
    c5 = pd.DataFrame(dict(timestamp=t, open=pr, high=pr + 5, low=pr - 5, close=pr, volume=1.0))
    return S.Context(c5, resample(c5, M15), resample(c5, 4 * M15), resample(c5, 16 * M15), timing=timing,
                     use_walls=False, use_delta=False, use_funding=False)
def short_sig(ctx, i, stop=90300.0, target=89000.0):
    return S.Signal("SWEEP", "short", int(ctx.t5[i]) + M5, float(ctx.c[i]), stop, target, {"level": 1})
prices = [90000.0] * 60
close_t = lambda ctx, k: int(ctx.t5[k]) + M5
ctx = flat_ctx(prices, None); ctx.timing = StubTiming(pass_from=close_t(ctx, 52))
prices2 = prices[:]; prices2[52] = 89950.0
ctx = flat_ctx(prices2, None); ctx.timing = StubTiming(pass_from=close_t(ctx, 52))
got = {k: ctx._rsi_gate(k, close_t(ctx, k), [short_sig(ctx, 50)] if k == 50 else []) for k in (50, 51, 52)}
check("arming: setup waits while RSI hasn't turned", got[50] == [] and got[51] == [])
check("arming: enters on the later candle where the turn qualifies, at that candle's price",
      len(got[52]) == 1 and got[52][0].entry == 89950.0 and got[52][0].reasons["waited"] == "10 min" and not ctx.armed,
      got[52][0].reasons if got[52] else None)
ctx = flat_ctx(prices, None); ctx.timing = StubTiming(pass_from=None, window=10 * 60_000)
out = [ctx._rsi_gate(k, close_t(ctx, k), [short_sig(ctx, 50)] if k == 50 else []) for k in (50, 51, 52)]
check("arming: no qualifying turn within the learned window -> expires, logged", out == [[], [], []] and not ctx.armed
      and "expired" in ctx.blocked[0].reasons["gate"], ctx.blocked[0].reasons.get("gate") if ctx.blocked else None)
p3 = prices[:]; p3[51] = 90400.0                                   # spikes through the stop while waiting
ctx = flat_ctx(p3, None); ctx.timing = StubTiming(pass_from=close_t(ctx, 52))
ctx._rsi_gate(50, close_t(ctx, 50), [short_sig(ctx, 50)]); r51 = ctx._rsi_gate(51, close_t(ctx, 51), [])
check("arming: price hits the stop while waiting -> cancelled, never entered", r51 == [] and not ctx.armed
      and "cancelled" in ctx.blocked[0].reasons["gate"])
p4 = prices[:]; p4[51] = 89200.0                                   # most of the move already gone
ctx = flat_ctx(p4, None); ctx.timing = StubTiming(pass_from=close_t(ctx, 51))
ctx._rsi_gate(50, close_t(ctx, 50), [short_sig(ctx, 50)]); r51 = ctx._rsi_gate(51, close_t(ctx, 51), [])
check("arming: turn comes too late (reward:risk now below minimum) -> skipped", r51 == [] and "too low" in ctx.blocked[0].reasons["gate"])
ctx = flat_ctx(prices, None); ctx.timing = StubTiming(pass_from=None)
ctx._rsi_gate(50, close_t(ctx, 50), [short_sig(ctx, 50)]); ctx._rsi_gate(51, close_t(ctx, 51), [short_sig(ctx, 51)])
check("arming: a repeat of the same setup replaces the older one (no duplicates)", len(ctx.armed) == 1 and ctx.armed[0]["t"] == close_t(ctx, 51))
print(f"\n{sum(R)}/{len(R)} passed")
