"""Each bot's own take-profit rule (Dec 2026):
  Project, Breakeven, AMD, VWAP, Learned Filter's starting plan: exactly 1:1 after costs.
  Smart Exits: 1:1, or a 1h+ level within 0.2R of it.
  Trendlines / Floors+Ceilings: the next 15m/1h line / floor-ceiling ahead; past 4R a closer one, else capped at 4R.
  Learned Filter: moves off 1:1 to a level only when its memory proves that level pays more."""
import _setup
import numpy as np
import project as P, project_clones as X, strategy as S, strategy_vwap as V, trade_brain as TB, backtest as B
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M5, H = 300_000, 3_600_000
rr = lambda c, st, tg, cfg: S.net_rr(c, st, tg, cfg)

# ---------- which bot uses which rule ----------
check("Project: exactly 1:1 (no band)", P.CONFIG["target_band"] == 0 and P.CONFIG["default_rr"] == 1.0)
check("Breakeven, AMD and the Learned Filter's starting plan: exactly 1:1 too",
      all(r.CONFIG["target_band"] == 0 for r in (X.BE, X.AMDR, X.LEARN)))
check("Smart Exits: 1:1 with the 0.8-1.2R band", X.SMART.CONFIG["target_band"] == 0.2)
check("Trendlines and Floors/Ceilings: 4R limit, 15m/1h targets",
      X.TREND.CONFIG["tl_max_rr"] == 4.0 and X.FLOOR.CONFIG["fc_max_rr"] == 4.0
      and tuple(X.TREND.CONFIG["tl_target_tfs"]) == ("15m", "1h") and tuple(X.FLOOR.CONFIG["fc_target_tfs"]) == ("15m", "1h"))
check("VWAP: 1:1, not VWAP itself", V.CONFIG["default_rr"] == 1.0 and V.CONFIG["vwap_target"] is False)

# ---------- 1:1 and the band ----------
cfg = P.CONFIG
for side, stop in (("long", 99.0), ("short", 101.0)):
    one = P.one_to_one(100.0, stop, side, cfg)
    check(f"one_to_one {side}: pays exactly 1R after costs", abs(rr(100.0, stop, one, cfg) - 1.0) < 1e-9, one)
    lvl = [(101.05 if side == "long" else 98.95, "1h swing")]
    check(f"band 0 ({side}): a level near 1:1 is ignored", P.band_target(100.0, stop, side, lvl, cfg)[0] == one)
    sc = X.SMART.CONFIG
    tp, nm = P.band_target(100.0, stop, side, lvl, sc)
    check(f"band 0.2 ({side}): a level at ~1.05R wins", nm == "1h swing" and abs(rr(100.0, stop, tp, sc) - 1.0) <= 0.2, round(rr(100.0, stop, tp, sc), 3))

# ---------- Trendlines / Floors: next level, closer past 4R, cap ----------
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
ctx = X.TrendlineContext(c5, c15, c1h, c4h, delta={}, timing=None, armed={}, cfg=X.TREND.CONFIG)
tc = X.TREND.CONFIG
c = 100.0
for side in ("long", "short"):
    sg = 1 if side == "long" else -1
    stop = c - sg * 1.0
    far = c + sg * 7.0
    tp, why = ctx.level_target(c, stop, side, [(c + sg * 2.0, "15m trendline")], [], 0.45, 4.0, "trendlines")
    check(f"{side}: next 15m line at ~2R is the target", "in front of the next 15m trendline" in why and 1.5 < rr(c, stop, tp, tc) < 2.1, why)
    tp, why = ctx.level_target(c, stop, side, [(far, "1h trendline")], [(c + sg * 3.0, "4h trendline")], 0.45, 4.0, "trendlines")
    check(f"{side}: next line 7R away -> the closer 4h line inside 4R", "instead" in why and "4h trendline" in why
          and 2.5 < rr(c, stop, tp, tc) <= 4.0, why)
    tp, why = ctx.level_target(c, stop, side, [(far, "1h trendline")], [(c + sg * 0.2, "4h trendline")], 0.45, 4.0, "trendlines")
    check(f"{side}: nothing usable closer -> capped at exactly 4R", "capped" in why and abs(rr(c, stop, tp, tc) - 4.0) < 1e-9, why)
    tp, why = ctx.level_target(c, stop, side, [], [], 0.45, 4.0, "trendlines")
    check(f"{side}: no line ahead at all -> 1:1", abs(rr(c, stop, tp, tc) - 1.0) < 1e-9, why)
    tp, why = ctx.level_target(c, stop, side, [(c - sg * 2.0, "1h trendline")], [], 0.45, 4.0, "trendlines")
    check(f"{side}: a line behind price is never a target", abs(rr(c, stop, tp, tc) - 1.0) < 1e-9, why)

t = int(c5.timestamp.iloc[-1])
lines, _ = ctx.trendlines(t)
check("Trendlines: draws 15m lines too (the target lines)", any(x["tf"] == "15m" for x in lines), {x["tf"] for x in lines})
fctx = X.FloorsContext(c5, c15, c1h, c4h, delta={}, timing=None, armed={}, cfg=X.FLOOR.CONFIG)
lo = fctx.floors_ceilings(t, X.FLOOR.CONFIG["fc_target_tfs"])
hi = fctx.floors_ceilings(t)
check("Floors/Ceilings: 15m/1h floors and ceilings for targets, apart from the 4h/daily ones",
      len(lo) >= 3 and all(set(x["tfs"].split("+")) <= {"15m", "1h"} for x in lo), (len(lo), len(hi)))
check("Floors/Ceilings: the entry rule still uses 4h/daily levels", all(set(x["tfs"].split("+")) <= {"4h", "1d"} for x in hi))

# ---------- VWAP ----------
vctx = V.Context(c5, cfg=V.CONFIG)
sigs = [s for i in range(len(c5) - 3000, len(c5) - 1) for s in vctx.evaluate(i)]
check("VWAP: every target is exactly 1:1 after costs", sigs and all(abs(rr(s.entry, s.stop, s.target, V.CONFIG) - 1.0) < 1e-9 for s in sigs),
      len(sigs))
ok = True
for i in range(len(c5) - 3000, len(c5) - 1):
    got = {s.side for s in vctx.evaluate(i)}
    ready = {x["side"] for x in vctx.diagnose(i) if x["ready"]}
    ok &= got == ready
check("VWAP: checklist still matches the entries", ok)
old = V.Context(c5, cfg=dict(V.CONFIG, vwap_target=True))
s_old = [s for i in range(len(c5) - 3000, len(c5) - 1) for s in old.evaluate(i)]
check("VWAP: vwap_target=True brings back the old VWAP target", s_old and all(abs(s.target - s.reasons["vwap"]) < 0.1 for s in s_old))


# ---------- Learned Filter: target ideas on its signals, Project's decisions unchanged ----------
class Gate:
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None): return (t // M5) % 3 == 0, {"mode": "normal", "15m_rsi": "stub"}
rng = np.random.default_rng(11)
delta = {int(t): float(rng.normal(0, 30)) for t in c5.timestamp}
a0 = len(c5) - 3000
pc = P.Context(c5, c15, c1h, c4h, delta=delta, timing=Gate(), armed={}, cfg=P.CONFIG)
lc = X.LearnedContext(c5, c15, c1h, c4h, delta=delta, timing=Gate(), armed={}, cfg=X.LEARN.CONFIG)
key = lambda s: (s.setup, s.side, s.time, round(s.entry, 6), round(s.stop, 6), round(s.target, 6))
sp, sl = [], []
for i in range(a0, len(c5) - 1):
    sp += [key(s) for s in pc.evaluate(i)]
    out = lc.evaluate(i)
    sl += [key(s) for s in out]
    for s in out:
        sl_opts = getattr(s, "target_options", None)
        if sl_opts is None:
            ok = False
check("Learned Filter: exactly Project's entries, stops and 1:1 targets", sp == sl and len(sp) > 0, len(sp))
lc2 = X.LearnedContext(c5, c15, c1h, c4h, delta=delta, timing=Gate(), armed={}, cfg=X.LEARN.CONFIG)
opts = [o for i in range(a0, len(c5) - 1) for s in lc2.evaluate(i) for o in s.target_options]
kind = lambda nm: "trendline" if "trendline" in nm else "floor/ceiling" if ("floor" in nm or "ceiling" in nm) else "level"
kinds = {kind(o[1]) for o in opts}
check("Learned Filter: its signals carry target ideas of every kind (1h+ levels, floors/ceilings, trendlines)",
      kinds == {"trendline", "floor/ceiling", "level"}, (len(opts), sorted(kinds), opts[:3]))

# the chooser itself, on a made-up memory
lf = TB.LearnedFilter(type("FM", (), {"finished": lambda self: []})(), X.LEARN.CONFIG)
sig = S.Signal("REVERSAL", "long", 10 ** 12, 100.0, 99.0, P.one_to_one(100.0, 99.0, "long", X.LEARN.CONFIG), {})
opts = [(102.0, "1h swing high 102"), (100.6, "15m ceiling 100.6")]
def mem(res, best, rr0=1.0, n=60):
    lf.res = np.array([res] * n); lf.best_r = np.full(n, best); lf.rr0 = np.full(n, rr0)
    lf.cost_r = np.full(n, 0.02); lf.r = np.zeros(n); lf.t = np.arange(n)
    return np.arange(n)
idx = mem("time", 2.5)
ch = lf.choose_target(idx, sig, opts)
check("chooser: similar setups all ran 2.5R then timed out -> targets the 2R level", ch and ch["name"].startswith("1h swing high"), ch)
idx = mem("stop", 1.3)
check("chooser: they reached 1.3R then got stopped -> keeps 1:1 (2R never paid, 0.6R pays less)", lf.choose_target(idx, sig, opts) is None)
x0 = abs(sig.target - sig.entry) / abs(sig.entry - sig.stop)       # the planned 1:1 (a bit over 1 in price: costs)
idx = mem("target", x0, rr0=x0)
check("chooser: they hit a 1R target (can't tell what came after) -> no further target (cautious)", lf.choose_target(idx, sig, opts) is None)
idx = mem("stop", 0.7)
ch = lf.choose_target(idx, sig, opts)
check("chooser: they all turned at 0.7R and got stopped -> the nearer 0.6R ceiling", ch and ch["name"].startswith("15m ceiling"), ch)
idx = mem("time", 2.5, n=20)
check("chooser: fewer than 30 similar setups -> no change", lf.choose_target(idx, sig, opts) is None)
idx = mem("time", 2.5)
lf.best_r[:30] = 0.5                                     # only the newer half liked the far target
lf.res[:30] = "stop"
check("chooser: has to hold in both the older and newer half", lf.choose_target(idx, sig, opts) is None)

import terminal as T
pl = dict(depth_r=0.0, stop_frac=1.0, target_frac=1.0, target_price=102.0 - 0.0111, note="memory says: target the 1h swing high")
use = T.PaperBot.placed(sig, pl)
check("terminal: the chosen target replaces 1:1, entry and stop unchanged", use.target == pl["target_price"]
      and use.entry == sig.entry and use.stop == sig.stop and "learned" in use.reasons, use)
check("terminal: no choice -> the signal as planned", T.PaperBot.placed(sig, dict(depth_r=0.0, stop_frac=1.0, target_frac=1.0)) is sig)

print(f"\n{sum(R)}/{len(R)} passed")
