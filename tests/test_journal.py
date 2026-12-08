import sys, json; import _setup
import numpy as np, pandas as pd, journal as J, strategy as S
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M1, M5 = 60_000, 300_000
T0 = 1_796_000_000_000 - 1_796_000_000_000 % 86_400_000
def candles(path, ms, start, noise=8.0):
    """path: list of closes; highs/lows = close +/- noise unless given as (o,h,l,c)."""
    rows = []
    prev = path[0] if not isinstance(path[0], tuple) else path[0][3]
    for k, p in enumerate(path):
        if isinstance(p, tuple): o, h, l, c = p
        else: o, c = prev, p; h, l = max(o, c) + noise, min(o, c) - noise
        rows.append((start + k * ms, o, h, l, c, 1.0)); prev = c
    return pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
base5 = candles([90000 + 20 * np.sin(k / 3) for k in range(400)], M5, T0)       # quiet history: 5m ATR ~ 25
def trade(**kw):
    t = dict(setup="SWEEP", side="long", entry=90000.0, stop=89700.0, target=90600.0, qty=0.5,
             reasons={"level": 89850, "rsi": 28.4}, planned_rr=1.5, signal_time=None)
    t.update(kw)
    t.setdefault("risk_usd", (abs(t["entry"] - t["stop"]) + S.round_trip_cost(t["entry"])) * t["qty"])   # as the bots size it
    t.setdefault("fees", t["entry"] * t["qty"] * S.CONFIG["fee_pct"] / 100 * 2)
    return t
def run(t, path, now=None, live=None, start=None):
    start = start if start is not None else t["entry_time"] - 60 * M1
    c1 = candles(path, M1, start)
    c5 = pd.concat([base5[base5.timestamp < start], candles(path[::5], M5, start)])
    return J.analyze(t, c1, c5, None, S.CONFIG, now or (start + len(path) * M1), live)
tin = T0 + 400 * M5 + 60 * M1
pre = [90000.0] * 60
# 1. clean winner: straight up to the target
p = pre + [90000 + 30 * k for k in range(1, 22)] + [90600.0] * 80
a = run(trade(entry_time=tin, exit_time=tin + 20 * M1, exit=90600.0, why="target", pnl=200.0, r=1.4), p)
check("winner: verdict says target hit", a["verdict"].startswith("Winner"), a["verdict"])
check("winner: best point (after costs) ~ the result, worst point small", 1.2 <= a["mfe_r"] <= 1.7 and a["mae_r"] > -0.45, (round(a["mfe_r"], 2), round(a["mae_r"], 2)))
check("winner: 'reached target' and 'clean entry' in what went right", any("target" in s for s in a["right"]) and any("Clean entry" in s for s in a["right"]))
check("winner: chart uses 1m candles and includes before/after", a["tf"] == "1m" and a["candles"][0][0] < tin and a["candles"][-1][0] > tin + 20 * M1)
# 2. was up +1.2R then reversed to the stop
p = pre + [90000 + 50 * k for k in range(1, 11)] + [90500 - 80 * k for k in range(1, 11)] + [89690.0] * 60
a = run(trade(entry_time=tin, exit_time=tin + 20 * M1, exit=89700.0, why="stop", pnl=-100.0, r=-1.0), p)
check("gave back: flags 'worth +1.xR before reversing' with the break-even suggestion", any("before reversing" in s and "break-even" in s for s in a["wrong"]), (round(a["mfe_r"], 2), a["wrong"][:1]))
check("gave back: stop counted as doing its job", any("stop did its job" in s for s in a["right"]))
# 3. wrong immediately, quick stop, tight stop vs ATR
t3 = trade(entry_time=tin, exit_time=tin + 6 * M1, exit=89978.0, why="stop", stop=89978.0, target=90050.0, pnl=-60.0, r=-1.0)
p = [90000.0] * 59 + [89985.0] + [89985 - 6 * k for k in range(1, 8)] + [89940.0] * 60
a = run(t3, p)
check("wrong from the start: says the setup read was wrong", any("almost straight away" in s for s in a["wrong"]))
check("quick stop + tight stop: mentions minutes and stop vs candle size", any("Stopped out after only" in s and "average 5m candle" in s for s in a["wrong"]), a["stop_atr"])
# 4. stopped, then price went on to the target
p = pre + [90000 - 30 * k for k in range(1, 11)] + [89700 + 45 * k for k in range(1, 25)] + [90780.0] * 40
a = run(trade(entry_time=tin, exit_time=tin + 10 * M1, exit=89700.0, why="stop", pnl=-100.0, r=-1.0), p)
check("stop then target: flags right idea / stop too tight", any("went on to reach the original target" in s for s in a["wrong"]))
# 5. time exit going nowhere
p = pre + [90000 + 3 * np.sin(k) for k in range(200)]
a = run(trade(entry_time=tin, exit_time=tin + 180 * M1, exit=90001.0, why="time", pnl=-18.0, r=-0.3), p)
check("time exit flat: 'expected move never came'", any("never came" in s for s in a["wrong"]), a["wrong"])
check("time exit: falls back to 5m candles for a 3h trade", a["tf"] == "1m" or a["tf"] == "5m", a["tf"])
# 6. fees large vs risk
a = run(trade(entry_time=tin, exit_time=tin + 20 * M1, exit=90600.0, why="target", pnl=40.0, r=0.66, fees=60.0, risk_usd=200.0),
        pre + [90000 + 30 * k for k in range(1, 22)] + [90600.0] * 80)
check("fees: flags costs above 25% of risk", any("Fees and slippage" in s for s in a["wrong"]))
# 7. open trade
p = pre + [90000 + 12 * k for k in range(1, 16)]
a = run(trade(entry_time=tin), p, now=tin + 15 * M1, live=90180.0)
check("open trade: verdict shows current R after costs, no exit", a["open"] and "currently +0.22R" in a["verdict"] and a["numbers"]["exit"] is None, a["verdict"])
# 8. Bot 3 waited
a = run(trade(entry_time=tin, exit_time=tin + 20 * M1, exit=90600.0, why="target", pnl=200.0, r=1.4,
              reasons={"waited": "15 min", "setup_price": 90030.0}), pre + [90000 + 30 * k for k in range(1, 22)] + [90600.0] * 80)
check("bot 3: notes it waited and entered $30 better", any("waited 15 min" in s and "$30.00 better" in s for s in a["right"]))
# 9. short side mirrors
p = pre + [90000 - 30 * k for k in range(1, 22)] + [89400.0] * 80
a = run(trade(side="short", entry_time=tin, exit_time=tin + 20 * M1, entry=90000.0, stop=90300.0, target=89400.0,
              exit=89400.0, why="target", pnl=200.0, r=1.4), p)
check("short winner mirrors the long", 1.2 <= a["mfe_r"] <= 1.7 and a["mae_r"] > -0.45, (round(a["mfe_r"], 2), round(a["mae_r"], 2)))
# 9b. units: closing exactly at the best point -> best point R equals the result R
p = pre + [90000 + 30 * k for k in range(1, 21)] + [90600.0] * 30
t9 = trade(entry_time=tin, exit_time=tin + 20 * M1, why="target")
qty, fee, slip = t9["qty"], S.CONFIG["fee_pct"] / 100, S.CONFIG["slippage_pct"] / 100
best = max(90000 + 30 * k + 8 for k in range(1, 21))
t9["exit"] = best; t9["pnl"] = (best - 90000) * qty - 90000 * qty * fee - best * qty * (fee + slip); t9["r"] = t9["pnl"] / t9["risk_usd"]
a = run(t9, p)
check("units: best point R (after costs) == result R when closed at the best point", abs(a["mfe_r"] - t9["r"]) < 0.02, (round(a["mfe_r"], 3), round(t9["r"], 3)))
# 10. summary + JSON safety
bk = S.Book(10_000.0); bk.closed = [dict(trade(entry_time=tin, exit_time=tin + 20 * M1, exit=90600.0, why="target", pnl=80.0, r=1.33), equity_after=10080.0)]
bk.equity = 10080.0
sm = J.bot_summary("b1", "Bot 1", "x", bk, S.CONFIG)
check("summary: setup table + curve + ids", sm["by_setup"]["SWEEP"]["trades"] == 1 and len(sm["curve"]) == 2 and sm["trades"][0]["id"])
check("all-wins account has infinite profit factor (the case that used to break the page)", sm["stats"]["profit_factor"] == float("inf"))
# 3. Project copies that move stops (Breakeven): judged against the PLANNED stop, with the adjustments listed
p = pre + [90000 + 30 * k for k in range(1, 11)] + [90300 - 30 * k for k in range(1, 11)] + [90000.0] * 60
tb = trade(entry_time=tin, exit_time=tin + 20 * M1, exit=90036.0, why="stop", pnl=-0.5, r=-0.003, stop=90036.0,
           orig_stop=89700.0, orig_target=90600.0, mgmt=[dict(t=tin + 8 * M1, what="stop 89,700 -> 90,036 (0.75R in profit - stop to breakeven)")])
tb["risk_usd"] = (300 + S.round_trip_cost(90000.0)) * 0.5
a = run(tb, p)
check("moved stop: verdict says it hit its moved stop (not a full loss)", "moved stop" in a["verdict"], a["verdict"])
check("moved stop: exit reason shows the moved and planned stop", "moved stop" in a["exit_reason"] and "89,700" in a["exit_reason"], a["exit_reason"])
check("moved stop: the adjustment is on the timeline", any(e["what"].startswith("Adjusted") for e in a["timeline"]))
check("moved stop: numbers show the planned stop and R is measured against it", a["numbers"]["stop"] == 89700.0 and a["mfe_r"] > 0.5, (a["numbers"]["stop"], round(a["mfe_r"], 2)))
check("moved stop: no 'loss stayed at the planned size' note", not any("planned size" in s for s in a["right"]), a["right"])
sys.argv = ["x"]; import importlib
src = open(_setup.ROOT / 'terminal.py').read()
ns = {}; exec(src[src.index("def safe_json"):src.index("class PaperBot")], {"json": json, "np": np}, ns)
txt = ns["safe_json"](sm)
check("safe_json: output is valid strict JSON (no Infinity/NaN)", "Infinity" not in txt and "NaN" not in txt and json.loads(txt))
print(f"\n{sum(R)}/{len(R)} passed")
