import sys; import _setup
import numpy as np, pandas as pd, project as P, strategy as S, rsi_timing as RT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M5 = 300_000
T0 = 1_797_000_000_000 - 1_797_000_000_000 % 86_400_000

class Stub:
    """Stand-in for the learned RSI gate: passes only at chosen (candle close, side) moments."""
    def __init__(self, allow=()): self.allow = set(allow)
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None):
        ok = (t, side) in self.allow
        return ok, {"mode": "normal", "15m_rsi": "stub " + ("pass" if ok else "fail")}

def resample(df, ms):
    g = df.groupby(df.timestamp // ms * ms)
    return pd.DataFrame(dict(timestamp=g.timestamp.first() // ms * ms, open=g.open.first(), high=g.high.max(),
                             low=g.low.min(), close=g.close.last(), volume=g.volume.sum())).reset_index(drop=True)
def build(closes, wicks=None):
    c = np.asarray(closes, float); o = np.r_[c[0], c[:-1]]
    w = np.full(len(c), 6.0) if wicks is None else wicks
    df = pd.DataFrame(dict(timestamp=T0 + np.arange(len(c)) * M5, open=o, high=np.maximum(o, c) + w,
                           low=np.minimum(o, c) - w, close=c, volume=1.0))
    return df
def ctx_for(df, delta, allow, upto=None):
    if upto is not None: df = df[df.timestamp <= upto].reset_index(drop=True)
    f = {tf: resample(df, ms) for tf, ms in (("15m", 900_000), ("1h", 3_600_000), ("4h", 14_400_000))}
    end = int(df.timestamp.iloc[-1]) + M5
    f = {tf: x[x.timestamp + ms <= end] for (tf, x), ms in zip(f.items(), (900_000, 3_600_000, 14_400_000))}
    return P.Context(df, f["15m"], f["1h"], f["4h"], delta=delta, timing=Stub(allow), armed={})
def run_all(ctx, a, b):
    out = {}
    for i in range(a, b):
        for s in ctx.evaluate(i): out.setdefault(i, []).append(s)
    return out
tc = lambda df, i: int(df.timestamp.iloc[i]) + M5

# ---------- uptrend, a high, a pullback, a rally back into the high ----------
path = []
p = 80000.0
for cyc in range(20):                                   # zig-zag uptrend: +1500 then -700, ~7.5h per cycle
    for k in range(60): p += 25; path.append(p)
    for k in range(30): p -= 23.3; path.append(p)
for k in range(48): p += 25; path.append(p)              # final leg to the high
PEAK_I = len(path) - 1; PEAK = p
for k in range(36): p -= 18; path.append(p)              # pullback (confirms the swing high)
for k in range(35): p += 18; path.append(p)              # rally back toward the high
TOUCH_I = len(path)
path.append(PEAK - 20)                                   # touch candle: wick into the high, close lower (bearish)
base_len = len(path)
def scenario(after):
    pp = path + after
    wk = np.full(len(pp), 6.0); wk[TOUCH_I] = 40.0           # long upper wick on the touch candle
    df = build(pp, wk)
    df.loc[TOUCH_I, "open"] = PEAK - 5; df.loc[TOUCH_I, "high"] = PEAK + 10; df.loc[TOUCH_I, "close"] = PEAK - 20
    return df
zero = lambda df: {int(t): 0.0 for t in df.timestamp}
# A: reversal short at the high: bearish close + delta negative + RSI gate passes
df = scenario([PEAK - 40 - 15 * k for k in range(40)])
d = zero(df); d[int(df.timestamp.iloc[TOUCH_I])] = -25.0
ctx = ctx_for(df, d, {(tc(df, TOUCH_I), "short")})
sig = run_all(ctx, TOUCH_I - 30, len(df) - 1)
hit = sig.get(TOUCH_I, [])
check("A: reaction at a 15m+ high + bearish 5m close + RSI + delta -> REVERSAL short on that candle",
      len(hit) == 1 and hit[0].setup == "REVERSAL" and hit[0].side == "short" and "high" in hit[0].reasons["origin"],
      hit[0].reasons if hit else sig)
check("A: stop above the reaction's high, target below", hit and hit[0].stop > PEAK and hit[0].target < hit[0].entry,
      (round(hit[0].stop), round(hit[0].target)) if hit else None)
check("A: nothing else fired anywhere (delta 0 elsewhere)", set(sig) == {TOUCH_I}, sorted(sig))
check("A: reversal taken -> its continuation watch is cancelled",
      not any(w["kind"] == "CONTINUATION" for w in ctx.mem["watches"]))
# D: same but RSI gate fails -> nothing
ctx = ctx_for(df, d, set())
check("D: RSI not turning fast enough -> no entry", not run_all(ctx, TOUCH_I - 30, len(df) - 1))
# D2: delta positive -> no short
d2 = zero(df); d2[int(df.timestamp.iloc[TOUCH_I])] = +25.0
ctx = ctx_for(df, d2, {(tc(df, TOUCH_I), "short")})
check("D2: delta disagrees -> no short", not run_all(ctx, TOUCH_I - 30, TOUCH_I + 1))
w = [x for x in ctx.mem["watches"] if x["kind"] == "CONTINUATION"]
check("B: uptrend + reaction at a high -> a continuation-long watch starts", len(w) == 1 and w[0]["side"] == "long" and not w[0]["active"],
      ctx.trend(int(df.timestamp.iloc[TOUCH_I])))
# B: no short taken, price corrects >= 1x 1h ATR, then a bullish 5m close with RSI + delta -> CONTINUATION long
after = [PEAK - 40 - 20 * k for k in range(30)]                     # correction of ~$640
low = after[-1]
after += [low + 4, low + 30, low + 60, low + 90]
ENTRY_I = base_len + 31                                              # first bullish candle after the low
dfB = scenario(after + [low + 100 + 5 * k for k in range(30)])
dB = zero(dfB); dB[int(dfB.timestamp.iloc[ENTRY_I])] = +30.0
ctx = ctx_for(dfB, dB, {(tc(dfB, ENTRY_I), "long")})
atr1h = ctx.atr1h_at(tc(dfB, ENTRY_I))
sig = run_all(ctx, TOUCH_I - 30, len(dfB) - 1)
hit = sig.get(ENTRY_I, [])
check("B: correction then bullish 5m close + RSI + delta -> exactly one long, the CONTINUATION (a gap reversal long was also ready)",
      len(hit) == 1 and hit[0].setup == "CONTINUATION" and hit[0].side == "long", ([(x.setup, x.side) for x in hit], round(atr1h)))
ctx = ctx_for(dfB, dB, {(tc(dfB, ENTRY_I), "long")})
run_all(ctx, TOUCH_I - 30, ENTRY_I + 1)                                   # stop right at the entry candle
cb = [c for c in ctx.diagnose(ENTRY_I) if c["setup"] == "REVERSAL" and c["side"] == "long"][0]
check("B: the reversal-long card explains it was beaten to the trade", not cb["ready"] and "one trade per direction" in (cb.get("note") or ""), cb.get("note"))
check("B: after the entry no other long watches remain", not any(w["side"] == "long" for w in ctx.mem["watches"]))
check("B: stop below the correction low, target no higher than the high", hit and hit[0].stop < low and hit[0].target <= PEAK,
      (round(hit[0].stop), round(hit[0].target), round(low), round(PEAK)) if hit else None)
check("B: the correction size was really >= 1x 1h ATR", PEAK - low >= atr1h, (round(PEAK - low), round(atr1h)))
# B2: same, but the bullish candle comes before the correction is deep enough -> no continuation yet
after2 = [PEAK - 40 - 4 * k for k in range(10)]
E2 = base_len + 10
dfB2 = scenario(after2 + [after2[-1] + 30 + 10 * k for k in range(20)])
dB2 = zero(dfB2); dB2[int(dfB2.timestamp.iloc[E2])] = +30.0
ctx = ctx_for(dfB2, dB2, {(tc(dfB2, E2), "long")})
check("B2: shallow dip (less than 1x 1h ATR) -> no continuation entry", not run_all(ctx, TOUCH_I - 30, len(dfB2) - 1))
# C: price closes above the high (+ near) before correcting -> continuation cancelled
afterC = [PEAK + 120 + 10 * k for k in range(10)] + [PEAK + 220 - 25 * k for k in range(40)]
dfC = scenario(afterC + [afterC[-1] + 40 + 5 * k for k in range(10)])
EC = base_len + len(afterC)
dC = zero(dfC); dC[int(dfC.timestamp.iloc[EC])] = +30.0
ctx = ctx_for(dfC, dC, {(tc(dfC, EC), "long")})
sigC = run_all(ctx, TOUCH_I - 30, len(dfC) - 1)
check("C: price broke through the high first -> no continuation entry from that reaction",
      not any(s.setup == "CONTINUATION" for v in sigC.values() for s in v), sigC)
# checklist agrees with the decision on the planted candles
ctx = ctx_for(dfB, dB, {(tc(dfB, ENTRY_I), "long")})
for i in range(TOUCH_I - 30, ENTRY_I + 1):
    out = ctx.evaluate(i)
cards = ctx.diagnose(ENTRY_I)
card = [c for c in cards if c["setup"] == "CONTINUATION" and c["side"] == "long"][0]
check("checklist: continuation-long card is READY with every line ticked on the entry candle",
      card["ready"] and all(x["ok"] for x in card["checks"]), [(x["name"], x["ok"]) for x in card["checks"]])

# ---------- E: reaction off a 1h imbalance (no perfect gap needed) ----------
q = 85000.0; pe = []
for k in range(600): q += 3 * np.sin(k / 7); pe.append(q)          # quiet range
IMB_START = len(pe)
for k in range(12): q += 55; pe.append(q)                           # one strong 1h candle up (~$660 body)
for k in range(48): q += 15; pe.append(q)                           # drift higher, away from the zone
zone_top = pe[IMB_START + 11]
while pe[-1] > zone_top + 25: q -= 14; pe.append(q)                 # come back down to just above the zone
TOUCHE = len(pe)
pe.append(zone_top - 60)                                            # dips into the zone...
ENTRYE = len(pe)
pe.append(zone_top + 10)                                            # ...bullish close back up
pe += [zone_top + 10 + 8 * k for k in range(30)]
dfE = build(pe)
dE = {int(t): 0.0 for t in dfE.timestamp}; dE[int(dfE.timestamp.iloc[ENTRYE])] = +20.0
ctxE = ctx_for(dfE, dE, {(tc(dfE, ENTRYE), "long")})
z = [x for x in ctxE.zones if x[1] == "long" and "imbalance" in x[4] and x[2] < zone_top <= x[3] + 1]
check("E: the strong 1h candle is recognised as a bullish imbalance zone", bool(z), z[:2])
sigE = run_all(ctxE, TOUCHE - 20, len(dfE) - 1)
hit = sigE.get(ENTRYE, [])
check("E: return into the imbalance + bullish close + RSI + delta -> REVERSAL long", len(hit) == 1 and hit[0].side == "long"
      and "imbalance" in hit[0].reasons["origin"], hit[0].reasons if hit else sigE)

# ---------- consistency, no look-ahead, null control on longer data ----------
import backtest as B
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
rng = np.random.default_rng(8)
delta = {int(t): float(rng.normal(0, 30)) for t in c5.timestamp}
tm = RT.RsiTiming({tf: B.load_candles(tf) for tf in ("15m", "30m", "1h", "4h")})
ctx = P.Context(c5, c15, c1h, c4h, delta=delta, timing=tm, armed={})
n5 = len(ctx.t5); a0 = n5 - 4000
mism, nsig, nready = [], 0, 0
for i in range(a0, n5 - 1):
    out = ctx.evaluate(i)
    got = {(s.setup, s.side) for s in out}
    ready = {(c["setup"], c["side"]) for c in ctx.diagnose(i) if c["ready"]}
    nsig += len(got)
    if got != ready: mism.append((i, got, ready))
check("checklist 'ready' == Project fires, on every candle (real gate, random delta)", not mism, f"{4000} candles, {nsig} signals" + (f" first {mism[0]}" if mism else ""))
# preview (diagnose without committing) == what evaluate then does
ctx2 = P.Context(c5, c15, c1h, c4h, delta=delta, timing=tm, armed={})
bad = 0
for i in range(a0, a0 + 1500):
    prev = {(c["setup"], c["side"]) for c in ctx2.diagnose(i) if c["ready"]} if i % 7 == 0 else None
    got = {(s.setup, s.side) for s in ctx2.evaluate(i)}
    if prev is not None and prev != got: bad += 1
check("checklist preview (before the bot acts) matches the decision it then makes", bad == 0, bad)
# no look-ahead: the same candles with all later data removed give the same signals
cut_t = int(ctx.t5[a0 + 2500])
def sigs(cx, a, b): return [(i, s.setup, s.side, round(s.entry, 2), round(s.stop, 2), round(s.target, 2)) for i in range(a, b) for s in cx.evaluate(i)]
full = P.Context(c5, c15, c1h, c4h, delta=delta, timing=tm, armed={})
cut = P.Context(c5[c5.timestamp <= cut_t], c15[c15.timestamp + 900_000 <= cut_t + M5], c1h[c1h.timestamp + 3_600_000 <= cut_t + M5],
                c4h[c4h.timestamp + 14_400_000 <= cut_t + M5], delta=delta, timing=tm, armed={})
end = int(np.searchsorted(cut.t5, cut_t))
sf, sc = sigs(full, a0, end), sigs(cut, a0, end)
check("no look-ahead: signals identical with all future candles removed", sf == sc, f"{len(sf)} signals")
print(f"\n{sum(R)}/{len(R)} passed")
