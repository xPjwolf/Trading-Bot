"""Take-profit rules (Dec 2026): every bot is back on its original targets and reward:risk floors, except
Trendlines and Floors/Ceilings: target the next 15m/1h line / floor-ceiling ahead; past 4R a closer one (4h lines,
4h/daily levels), else capped at 4R; nothing ahead = Project's target."""
import _setup
import project as P, project_clones as X, strategy as S, strategy_vwap as V, backtest as B
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
rr = lambda c, st, tg, cfg: S.net_rr(c, st, tg, cfg)

# ---------- the original rules are back ----------
check("Project: 1.5R floor, nearest 1h+ level up to 2R", P.CONFIG["min_rr"] == 1.5 and P.CONFIG["default_rr"] == 2.0
      and "target_band" not in P.CONFIG and P.CONFIG.get("target_at_levels", True))
check("Smart Exits, Breakeven, Learned Filter, AMD: Project's original settings",
      all(r.CONFIG[k] == P.CONFIG[k] for r in (X.SMART, X.BE, X.LEARN, X.AMDR) for k in ("min_rr", "default_rr")))
check("VWAP: 1.2R floor, target VWAP", V.CONFIG["min_rr"] == 1.2)
check("Trendlines and Floors/Ceilings: 1:1 floor, 4R limit, 15m/1h targets",
      X.TREND.CONFIG["tl_min_rr"] == 1.0 and X.FLOOR.CONFIG["fc_min_rr"] == 1.0
      and X.TREND.CONFIG["tl_max_rr"] == 4.0 and X.FLOOR.CONFIG["fc_max_rr"] == 4.0
      and tuple(X.TREND.CONFIG["tl_target_tfs"]) == ("15m", "1h") and tuple(X.FLOOR.CONFIG["fc_target_tfs"]) == ("15m", "1h"))

# ---------- Trendlines / Floors: next level, closer past 4R, cap ----------
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
ctx = X.TrendlineContext(c5, c15, c1h, c4h, delta={}, timing=None, armed={}, cfg=X.TREND.CONFIG)
tc = X.TREND.CONFIG
c = 100.0
for side in ("long", "short"):
    sg = 1 if side == "long" else -1
    stop = c - sg * 1.0
    far = c + sg * 7.0
    tp, why = ctx.level_target(c, stop, side, [(c + sg * 2.0, "15m trendline")], [], 1.0, 4.0, "trendlines")
    check(f"{side}: next 15m line at ~2R is the target", "in front of the next 15m trendline" in why and 1.5 < rr(c, stop, tp, tc) < 2.1, why)
    tp, why = ctx.level_target(c, stop, side, [(far, "1h trendline")], [(c + sg * 3.0, "4h trendline")], 1.0, 4.0, "trendlines")
    check(f"{side}: next line 7R away -> the closer 4h line inside 4R", "instead" in why and "4h trendline" in why
          and 2.5 < rr(c, stop, tp, tc) <= 4.0, why)
    tp, why = ctx.level_target(c, stop, side, [(far, "1h trendline")], [(c + sg * 1.2, "4h trendline")], 1.0, 4.0, "trendlines")
    check(f"{side}: the only closer idea pays under the 1:1 floor -> capped at exactly 4R", "capped" in why
          and abs(rr(c, stop, tp, tc) - 4.0) < 1e-9, why)
    tp, why = ctx.level_target(c, stop, side, [], [], 1.0, 4.0, "trendlines")
    check(f"{side}: no line ahead at all -> Project's target (None here)", tp is None and "Project's target" in why, why)
    tp, why = ctx.level_target(c, stop, side, [(c - sg * 2.0, "1h trendline")], [], 1.0, 4.0, "trendlines")
    check(f"{side}: a line behind price is never a target", tp is None, why)

t = int(c5.timestamp.iloc[-1])
lines, _ = ctx.trendlines(t)
check("Trendlines: draws 15m lines too (the target lines)", any(x["tf"] == "15m" for x in lines), {x["tf"] for x in lines})
fctx = X.FloorsContext(c5, c15, c1h, c4h, delta={}, timing=None, armed={}, cfg=X.FLOOR.CONFIG)
lo = fctx.floors_ceilings(t, X.FLOOR.CONFIG["fc_target_tfs"])
hi = fctx.floors_ceilings(t)
check("Floors/Ceilings: 15m/1h floors and ceilings for targets, apart from the 4h/daily ones",
      len(lo) >= 3 and all(set(x["tfs"].split("+")) <= {"15m", "1h"} for x in lo), (len(lo), len(hi)))
check("Floors/Ceilings: the entry rule still uses 4h/daily levels", all(set(x["tfs"].split("+")) <= {"4h", "1d"} for x in hi))

print(f"\n{sum(R)}/{len(R)} passed")
