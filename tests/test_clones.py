"""The four Project copies (project_clones.py): Smart Exits, Breakeven, Trendlines, Floors/Ceilings."""
import sys; import _setup
import numpy as np, pandas as pd
import project as P, project_clones as X, strategy as S, rsi_timing as RT, backtest as B
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M5, H = 300_000, 3_600_000
cfg = dict(P.CONFIG, **X.BREAKEVEN, **X.SMART_EXITS)

def make_pos(side="long", entry=100_000.0, stop=99_000.0, target=102_500.0, t=0):
    sig = S.Signal("REVERSAL", side, t, entry, stop, target, {})
    b = S.Book(10_000.0, cfg, P.SETUPS)
    # enter at the signal price minus the slippage it adds, so the fill is exactly `entry`
    slip = cfg["slippage_pct"] / 100
    pos = b.enter(sig, entry / (1 + slip) if side == "long" else entry / (1 - slip), t, "BTC")
    return b, pos

# ---------- the control group is untouched, and every clone is wired up the same way ----------
import subprocess
diff = subprocess.run(["git", "diff", "--stat", "HEAD", "--", "project.py", "rsi_timing.py"], cwd=_setup.ROOT,
                      capture_output=True, text=True).stdout.strip()
check("Project (the control group) files are unchanged", diff == "", diff)
names = [r.NAME for _, r, _, _, _ in X.CLONES]
check("copies named after their extra rule (plus the Learned Filter and AMD)", names == ["Project + Smart Exits", "Project + Breakeven",
      "Project + Trendlines", "Project + Floors/Ceilings", "Project + Learned Filter", "Project + AMD"], names)
check("each copy has its own paper account file", len({f for _, _, f, _, _ in X.CLONES} | {"project_account.json"}) == len(X.CLONES) + 1)
check("copies keep Project's entry settings (risk, R:R, max trades)", all(
    all(r.CONFIG[k] == P.CONFIG[k] for k in ("risk_pct", "min_rr", "default_rr", "max_open", "max_hold_h", "fee_pct", "slippage_pct"))
    for _, r, _, _, _ in X.CLONES))

src = open(_setup.ROOT / "terminal.py").read()
ctx_call = src[src.index("ctx = self.rules.Context(c5, c15"):]
ctx_call = ctx_call[:ctx_call.index(")\n")]
check("terminal hands each bot its OWN settings when it judges a candle", "cfg=self.cfg" in ctx_call, ctx_call[-60:])
check("terminal runs all the copies", "clones.CLONES" in src and all(k in src for k in ('data-b="b4"', 'data-b="b5"', 'data-b="b6"', 'data-b="b7"', 'data-b="b8"', 'data-b="b9"')))

# ---------- R helpers ----------
b, pos = make_pos()
check("test position fills at the planned price", abs(pos["entry"] - 100_000) < 1e-6, pos["entry"])
for r in (-0.5, 0.0, 0.75, 1.3):
    p = X.price_at_r(pos, r, cfg)
    check(f"price_at_r({r}) -> profit_r gives back {r}", abs(X.profit_r(pos, p, cfg) - r) < 1e-9, round(p, 2))
bs, ps = make_pos("short", 100_000.0, 101_000.0, 97_500.0)
p = X.price_at_r(ps, 0.6, cfg)
check("short: price_at_r / profit_r agree", abs(X.profit_r(ps, p, cfg) - 0.6) < 1e-9 and p < 100_000, round(p, 2))

# ---------- Breakeven ----------
for side, (b, pos) in (("long", make_pos()), ("short", make_pos("short", 100_000.0, 101_000.0, 97_500.0))):
    stop0 = pos["stop"]
    below = X.price_at_r(pos, cfg["be_trigger_r"] - 0.01, cfg)
    above = X.price_at_r(pos, cfg["be_trigger_r"] + 0.01, cfg)
    check(f"BE {side}: just under +{cfg['be_trigger_r']}R -> stop stays", X.be_manage_price(pos, below, 1, cfg) is None and pos["stop"] == stop0)
    note = X.be_manage_price(pos, above, 2, cfg)
    check(f"BE {side}: past +{cfg['be_trigger_r']}R -> stop moves to breakeven, logged", note and "breakeven" in note
          and pos["orig_stop"] == stop0 and len(pos["mgmt"]) == 1, note)
    check(f"BE {side}: breakeven stop sits on the profit side of entry (covers costs)",
          (pos["stop"] > pos["entry"]) if side == "long" else (pos["stop"] < pos["entry"]), (pos["entry"], round(pos["stop"], 2)))
    check(f"BE {side}: only moves once", X.be_manage_price(pos, X.price_at_r(pos, 1.5, cfg), 3, cfg) is None and len(pos["mgmt"]) == 1)
    b.on_price(10, pos["stop"])                       # price comes back to the breakeven stop
    x = b.closed[-1]
    check(f"BE {side}: stopped at breakeven -> about $0 (within 1 cent per $10 risked)", abs(x["pnl"]) < 0.001 * x["risk_usd"] and x["why"] == "stop",
          f"pnl ${x['pnl']:.4f}")
cf = dict(cfg, be_cover_costs=False)
b, pos = make_pos()
X.be_manage_price(pos, X.price_at_r(pos, 0.8, cf), 1, cf)
check("BE setting be_cover_costs=False -> stop exactly at entry", abs(pos["stop"] - pos["entry"]) < 1e-9)
cf = dict(cfg, be_trigger_r=0.5)
b, pos = make_pos()
check("BE trigger is adjustable (0.5R)", X.be_manage_price(pos, X.price_at_r(pos, 0.55, cf), 1, cf) is not None)

class _C:                                                # a one-candle stand-in for the bot's view of the chart
    def __init__(self, t, hi, lo): self.t5, self.h, self.l = np.array([t]), np.array([hi]), np.array([lo])
b, pos = make_pos(t=1_000_000)
hi = X.price_at_r(pos, 1.0, cfg)
check("BE: the entry candle's high (maybe printed before the trade existed) doesn't trigger it",
      X.be_manage_candle(_C(1_000_000 - 60_000, hi, 99_900.0), 0, pos, cfg) is None and "mgmt" not in pos)
check("BE: a later candle reaching the trigger does", X.be_manage_candle(_C(1_000_000 + 240_000, hi, 99_900.0), 0, pos, cfg) is not None)

# ---------- shared data for the strategy-level checks ----------
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
rng = np.random.default_rng(11)
delta = {int(t): float(rng.normal(0, 30)) for t in c5.timestamp}

class Gate:
    """RSI gate stand-in that passes on ~1 candle in 3 (fixed per candle), so the test sees plenty of entries."""
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None):
        ok = (t // M5) % 3 == 0
        return ok, {"mode": "normal", "15m_rsi": "stub"}

def ctx_of(Ctx, rules_cfg, upto=None, df5=c5):
    a, b_, c, d = df5, c15, c1h, c4h
    if upto is not None:
        a = df5[df5.timestamp <= upto]
        b_, c, d = (f[f.timestamp + ms <= upto + M5] for f, ms in ((c15, 900_000), (c1h, H), (c4h, 4 * H)))
    return Ctx(a, b_, c, d, delta=delta, timing=Gate(), armed={}, cfg=rules_cfg)

n5 = len(c5); a0 = n5 - 3000
for key, r, _, _, _ in X.CLONES[2:4]:                 # the two copies with an extra ENTRY rule
    ctx = ctx_of(r.Context, r.CONFIG)
    mism, sigs = [], []
    for i in range(a0, n5 - 1):
        out = ctx.evaluate(i)
        got = {(s.setup, s.side) for s in out}
        ready = {(c["setup"], c["side"]) for c in ctx.diagnose(i) if c["ready"]}
        if got != ready: mism.append((i, got, ready))
        sigs += out
    check(f"{r.NAME}: checklist 'ready' == entries on every candle", not mism, f"{len(sigs)} entries" + (f" first {mism[0]}" if mism else ""))
    check(f"{r.NAME}: takes some trades on 3000 practice candles", len(sigs) > 0, len(sigs))
    tag = "trendline" if key == "b6" else "htf_level"
    check(f"{r.NAME}: every entry records why the extra rule passed", all(s.reasons.get(tag) for s in sigs),
          sigs[0].reasons.get(tag) if sigs else None)
    own = r.CONFIG["tl_min_rr" if key == "b6" else "fc_min_rr"]
    check(f"{r.NAME}: every entry still meets its own reward:risk floor ({own:g}) after costs",
          all(S.net_rr(s.entry, s.stop, s.target, r.CONFIG) >= own - 1e-9 for s in sigs))
    rrs = [S.net_rr(s.entry, s.stop, s.target, r.CONFIG) for s in sigs]
    mx = r.CONFIG["tl_max_rr" if key == "b6" else "fc_max_rr"]
    tfs = r.CONFIG["tl_target_tfs" if key == "b6" else "fc_target_tfs"]
    check(f"{r.NAME}: no target pays more than {mx:g}R", all(x <= mx + 1e-6 for x in rrs), sorted(round(x, 2) for x in rrs)[-3:])
    nxt = [s for s in sigs if "in front of the next" in s.reasons.get("target", "")]
    check(f"{r.NAME}: targets sit in front of the next {'/'.join(tfs)} {'trendline' if key == 'b6' else 'floor/ceiling'} ahead",
          len(nxt) > len(sigs) / 3 and all(any(f"next {tf}" in s.reasons["target"] or f"next {tf}+" in s.reasons["target"]
                                               for tf in tfs) for s in nxt),
          f"{len(nxt)} of {len(sigs)}: {nxt[0].reasons.get('target') if nxt else ''}")
    check(f"{r.NAME}: R:R isn't fixed (targets come from the levels)", len({round(x, 2) for x in rrs}) > len(rrs) / 2,
          sorted(round(x, 2) for x in rrs)[:5])
    st = [s for s in sigs if s.setup == "REVERSAL"]
    check(f"{r.NAME}: reversal stops sit beyond the {'line' if key == 'b6' else 'level'} the trade reacted off",
          all("beyond the" in s.reasons.get("stop", "") for s in st) and
          sum(1 for s in st if ("trendline" if key == "b6" else ("floor" if s.side == "long" else "ceiling")) in s.reasons["stop"]) >= len(st) / 2,
          st[0].reasons.get("stop") if st else None)
    # no look-ahead
    cut_t = int(ctx.t5[a0 + 1800])
    full, cut = ctx_of(r.Context, r.CONFIG), ctx_of(r.Context, r.CONFIG, upto=cut_t)
    end = int(np.searchsorted(cut.t5, cut_t))
    f = lambda cx, a, b_: [(i, s.setup, s.side, round(s.entry, 2), round(s.stop, 2), round(s.target, 2)) for i in range(a, b_) for s in cx.evaluate(i)]
    sf, sc = f(full, a0, end), f(cut, a0, end)
    check(f"{r.NAME}: no look-ahead (same entries with all later candles removed)", sf == sc, f"{len(sf)} entries")
    dr = ctx.drawings(n5 - 2)
    check(f"{r.NAME}: has something to draw on the chart", isinstance(dr, list) and len(dr) > 0, dr[:1])

# Project entries with the same gate, for comparison
ctxP = ctx_of(P.Context, P.CONFIG)
nP = sum(len(ctxP.evaluate(i)) for i in range(a0, n5 - 1))
print(f"      (entries on the same candles: Project {nP})")

# ---------- Trendlines: geometry on a planted triangle ----------
T0 = 1_797_000_000_000 - 1_797_000_000_000 % 86_400_000
pts, p = [], 50_000.0
legs = [(+1, 2000), (-1, 1600), (+1, 1300), (-1, 1000), (+1, 750), (-1, 500)]      # contracting swings = triangle
for sgn, size in legs:
    for k in range(48):                                # 4h of 5m candles per leg
        p += sgn * size / 48; pts.append(p)
for k in range(36): p += 2; pts.append(p)              # drift sideways into the apex
c = np.asarray(pts); o = np.r_[c[0], c[:-1]]
df = pd.DataFrame(dict(timestamp=T0 + np.arange(len(c)) * M5, open=o, high=np.maximum(o, c) + 5, low=np.minimum(o, c) - 5, close=c, volume=1.0))
rs = lambda d, ms: d.groupby(d.timestamp // ms * ms).agg(timestamp=("timestamp", "first"), open=("open", "first"), high=("high", "max"),
                                                       low=("low", "min"), close=("close", "last"), volume=("volume", "sum")).reset_index(drop=True)
end = int(df.timestamp.iloc[-1]) + M5
f15, f1h, f4h = (x[x.timestamp + ms <= end] for x, ms in ((rs(df, 900_000), 900_000), (rs(df, H), H), (rs(df, 4 * H), 4 * H)))
tctx = X.TrendlineContext(df, f15, f1h, f4h, delta={}, timing=Gate(), armed={}, cfg=X.TREND.CONFIG)
lines, pats = tctx.trendlines(end)
l1 = [x for x in lines if x["tf"] == "1h"]
res = next((x for x in l1 if x["kind"] == "resistance"), None)
sup = next((x for x in l1 if x["kind"] == "support"), None)
check("Trendlines: falling resistance drawn through the lower highs", res and res["slope"] < 0, res)
check("Trendlines: rising support drawn through the higher lows", sup and sup["slope"] > 0, sup)
check("Trendlines: contracting swings are named a symmetrical triangle", pats.get("1h") == "symmetrical triangle", pats)
# break it: price rallies hard through the falling resistance
pts2 = pts + [p + 40 * k for k in range(1, 30)]
c = np.asarray(pts2); o = np.r_[c[0], c[:-1]]
df2 = pd.DataFrame(dict(timestamp=T0 + np.arange(len(c)) * M5, open=o, high=np.maximum(o, c) + 5, low=np.minimum(o, c) - 5, close=c, volume=1.0))
end2 = int(df2.timestamp.iloc[-1]) + M5
g15, g1h, g4h = (x[x.timestamp + ms <= end2] for x, ms in ((rs(df2, 900_000), 900_000), (rs(df2, H), H), (rs(df2, 4 * H), 4 * H)))
tctx2 = X.TrendlineContext(df2, g15, g1h, g4h, delta={}, timing=Gate(), armed={}, cfg=X.TREND.CONFIG)
lines2, _ = tctx2.trendlines(end2)
r2 = next((x for x in lines2 if x["tf"] == "1h" and x["kind"] == "resistance"), None)
check("Trendlines: a 1h close through the line is seen as a breakout", r2 and r2["broken_t"] is not None, r2)
ok, why, cap = tctx2.trendline_view(len(df2) - 1, "long", float(df2.low.iloc[-1]))
check("Trendlines: fresh breakout backs a long", ok and "broke above" in why, why)
ok, why, cap = tctx2.trendline_view(len(df2) - 1, "short", float(df2.high.iloc[-1]))
check("Trendlines: ...but not a short", not ok, why)
i_last = len(df) - 1
ok, why, cap = tctx.trendline_view(i_last, "long", float(df.low.iloc[i_last]))
check("Trendlines: a long right under unbroken resistance gets its target capped in front of the line",
      cap is not None and cap < res["p2"], (why, cap))

# ---------- Floors/Ceilings ----------
r = X.FLOOR
fctx = ctx_of(r.Context, r.CONFIG)
t_end = int(fctx.t5[-1])
lv = fctx.floors_ceilings(t_end)
check("Floors/Ceilings: finds 4h/daily levels", len(lv) >= 3, lv[:3])
check("Floors/Ceilings: levels that line up are grouped (touch counts)", any(x["touches"] >= 2 for x in lv), max(x["touches"] for x in lv))
r2 = dict(r.CONFIG, fc_min_touches=2)
fctx2 = ctx_of(r.Context, r2)
check("Floors/Ceilings: min touches is adjustable", all(x["touches"] >= 2 for x in fctx2.floors_ceilings(t_end))
      and len(fctx2.floors_ceilings(t_end)) < len(lv))
watches = []
for i in range(a0, n5 - 1):
    fctx.evaluate(i)
    watches += [w for w in fctx.mem["watches"] if w["kind"] == "REVERSAL"]
check("Floors/Ceilings: every reversal watch it keeps is at a floor/ceiling", watches and all(w.get("htf") for w in watches),
      watches[0].get("htf") if watches else None)

# ---------- Smart Exits ----------
r = X.SMART
sctx = ctx_of(P.Context, r.CONFIG)
cf = r.CONFIG
widened, beyond_cap, notes, exits, n_pos = 0, 0, 0, 0, 0
i = a0
while i < n5 - 200:
    side = "long" if (i // 50) % 2 else "short"
    e = float(sctx.c[i]); atr = float(sctx.atr[i]) * 3
    stop = e - atr if side == "long" else e + atr
    tgt = e + 3 * atr if side == "long" else e - 3 * atr
    b, pos = make_pos(side, e, stop, tgt, int(sctx.t5[i]) + M5)
    if pos is None:
        i += 97; continue
    pos["coin"] = "BTC"
    n_pos += 1
    risk0 = abs(e - stop)
    cost = S.round_trip_cost(e, cf)
    cap = e + (1 if side == "long" else -1) * cf["se_max_target_r"] * (risk0 + cost)
    for j in range(i + 1, i + 150):
        b.on_candle(int(sctx.t5[j]) + M5, sctx.h[j], sctx.l[j], sctx.c[j], "BTC")
        if not b.open: break
        res = X.se_manage_candle(sctx, j, pos, cf)
        if isinstance(res, tuple):
            exits += 1; b.exit(pos, float(sctx.c[j]), int(sctx.t5[j]) + M5, "managed exit"); break
        if res: notes += 1
        if (pos["stop"] < stop - 1e-9) if side == "long" else (pos["stop"] > stop + 1e-9): widened += 1
        if (pos["target"] > cap + 1e-6) if side == "long" else (pos["target"] < cap - 1e-6): beyond_cap += 1
    i += 97
check("Smart Exits: makes adjustments on real-looking price action", notes > 0, f"{notes} adjustments, {exits} early exits, {n_pos} trades")
check("Smart Exits: the stop never widens past the planned stop", widened == 0, widened)
check(f"Smart Exits: target never pushed past {cf['se_max_target_r']}R", beyond_cap == 0, beyond_cap)
# a weak move must never pull the target in to a loss, and tiny nudges are skipped (the old code did both)
def pull_stats(cfx):
    bad, tiny, pulls = 0, 0, 0
    i = a0
    while i < n5 - 200:
        side = "long" if (i // 50) % 2 else "short"
        e = float(sctx.c[i]); atr = float(sctx.atr[i]) * 3
        b, pos = make_pos(side, e, e - atr if side == "long" else e + atr, e + 3 * atr if side == "long" else e - 3 * atr,
                          int(sctx.t5[i]) + M5)
        if pos is None:
            i += 97; continue
        pos["coin"] = "BTC"
        for j in range(i + 1, i + 150):
            b.on_candle(int(sctx.t5[j]) + M5, sctx.h[j], sctx.l[j], sctx.c[j], "BTC")
            if not b.open: break
            st0, tg0 = pos["stop"], pos["target"]
            res = X.se_manage_candle(sctx, j, pos, cfx)
            if isinstance(res, tuple):
                b.exit(pos, float(sctx.c[j]), int(sctx.t5[j]) + M5, "managed exit"); break
            if not res: continue
            if "pulled in" in res:
                pulls += 1
                bad += X.profit_r(pos, pos["target"], cfx) < cfx["se_min_pull_r"] - 1e-6 if cfx["se_min_pull_r"] > -1 \
                    else X.profit_r(pos, pos["target"], cfx) < 0
            small = 0.1 * abs(pos["entry"] - pos["orig_stop"])
            tiny += (0 < abs(pos["stop"] - st0) < small) or (0 < abs(pos["target"] - tg0) < small)
        i += 97
    return bad, tiny, pulls
bad_old, tiny_old, _ = pull_stats(dict(cf, se_min_pull_r=-99, se_min_move_r=0))
bad_new, tiny_new, pulls_new = pull_stats(cf)
check("Smart Exits (old rule, for proof): pulled targets in to a loss or made tiny nudges", bad_old + tiny_old > 0, (bad_old, tiny_old))
check(f"Smart Exits: a weak move never pulls the target closer than +{cf['se_min_pull_r']}R", bad_new == 0, (bad_new, pulls_new))
check("Smart Exits: no tiny stop/target nudges", tiny_new == 0, tiny_new)
check("Smart Exits: nothing happens on the entry candle itself", X.se_manage_candle(sctx, a0, make_pos(t=int(sctx.t5[a0]) + M5 + 60_000)[1], cf) is None)
# invalidation: a long, while 1h/4h close against it and heavy selling hits the tape
j = n5 - 10
d_bad = dict(delta)
for t in sctx.t5[j - 3:j + 1]: d_bad[int(t)] = -500.0
ctx_bad = P.Context(c5, c15, c1h, c4h, delta=d_bad, timing=Gate(), armed={}, cfg=cf)
score, invalid, parts = X.score_move(ctx_bad, j, "long", cf)
dl = [p for p in parts if p.startswith("delta")]
check("Smart Exits: heavy opposing delta scores against the trade", dl and "opposes" in dl[0], parts)
score_s, _, parts_s = X.score_move(ctx_bad, j, "short", cf)
ds = [p for p in parts_s if p.startswith("delta")]
check("Smart Exits: ...and the same delta supports a short", ds and "supports" in ds[0], parts_s)
d_inv = dict(d_bad)
ctx_inv = P.Context(c5, c15, c1h, c4h, delta=d_inv, timing=Gate(), armed={}, cfg=dict(cf, se_invalid_score=99))
check("Smart Exits: invalid threshold is adjustable (score <= setting -> exit)", X.score_move(ctx_inv, j, "long", dict(cf, se_invalid_score=99))[1])
print(f"\n{sum(R)}/{len(R)} passed")
