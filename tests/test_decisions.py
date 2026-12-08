"""The decision log (every stop/target move, early exit and close "hold" call, with what it was worth against not
acting), the Learned Filter managing its trades from it, and the Brain tab that shows a brain growing."""
import json, tempfile, time; from pathlib import Path; import _setup
import numpy as np, pandas as pd
import trade_memory as M, trade_brain as TB, journal as J, strategy as S, strategy_vwap as V, project as P, project_clones as X
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M1, H = 60_000, 3_600_000
T0 = 1_796_000_000_000
cfg = dict(P.CONFIG, max_hold_h=12)
def bars(prices, t0):
    return pd.DataFrame([dict(timestamp=t0 + k * M1, open=c, high=h, low=l, close=c, volume=1) for k, (h, l, c) in enumerate(prices)])
def pos(**kw):
    p = dict(coin="BTC", setup="REVERSAL", side="long", entry=100.0, stop=99.0, target=102.0, entry_time=T0, qty=1.0)
    p.update(kw)
    return p

# ---------- categories ----------
K = M.decision_kind
check("kinds: stop to breakeven / lock profit / tighten / target closer / further",
      [K("move", "long", 100, 1, 99, 100, 102, None), K("move", "long", 100, 1, 99, 100.5, 102, None), K("move", "long", 100, 1, 99, 99.5, 102, None),
       K("move", "long", 100, 1, 99, None, 102, 101), K("move", "short", 100, 1, 101, None, 98, 97), K("exit", "long", 0, 1, 0, 0, 0, 0)]
      == ["stop_to_be", "stop_lock", "stop_tighten", "target_closer", "target_further", "exit"])

# ---------- the log: both paths followed, value = what it did - what not acting would have done ----------
tmp = Path(tempfile.mkdtemp()) / "paper" / "x_account.json"
log = M.DecisionLog(tmp, cfg)
t1 = T0 + 30 * M1
p = pos(stop=100.0, orig_stop=99.0)                                 # the bot just moved the stop to breakeven
r1 = log.record("b5", p, "Project + Breakeven", "move", 100.8, t1, {"trend": "with"}, old_stop=99.0, old_target=102.0)
check("record: trade state in R (now, minutes in, distance to stop / target), kind, snapshot version",
      r1["kind"] == "stop_to_be" and abs(r1["r_now"] - 0.8) < 1e-9 and r1["mins_in"] == 30 and abs(r1["to_stop_r"] - 1.8) < 1e-9
      and abs(r1["to_target_r"] - 1.2) < 1e-9 and r1["ver"] == M.SNAP_VER and r1["features"] == {"trend": "with"})
r2 = log.record("b4", pos(), "Project + Smart Exits", "exit", 100.8, t1, {})
r3 = log.record("b8", pos(), "brain", "hold", 101.0, t1, {})
c1 = bars([(100.9, 99.9, 100.2), (102.2, 100.1, 102.0)], t1)          # dips to 99.9 (breakeven stop hit), then the target
log.step({"BTC": c1}, now=t1 + 10 * M1, every_s=0)
d = {x["action"]: x for x in log.done}
check("move to breakeven, then the old target was hit -> the move cost 2R", d["move"]["r_did"] == 0.0 and abs(d["move"]["r_alt"] - 2) < 1e-9
      and abs(d["move"]["value"] + 2) < 1e-9, (d["move"]["r_did"], d["move"]["r_alt"]))
check("early exit at +0.8R, then the old target was hit -> the exit cost 1.2R", abs(d["exit"]["value"] + 1.2) < 1e-9, d["exit"]["value"])
check("hold at +1R and the target came -> holding was worth +1R vs closing", abs(d["hold"]["value"] - 1.0) < 1e-9, d["hold"]["value"])
log2 = M.DecisionLog(tmp, cfg)
check("log: kept quietly in its own file and read back after a restart", len(log2.finished()) == 3 and log.DONE.name == "x_account_decisions.jsonl")
old = dict(log2.done[0], ver=0); log2.done.append(old)
check("log: records from another snapshot version are never mixed in", len(log2.finished()) == 3)
log3 = M.DecisionLog(tmp.with_name("y_account.json"), cfg)
log3.record("b5", pos(), "x", "exit", 100.5, t1)
log3.step({"BTC": bars([(100.6, 100.4, 100.5)], t1)}, now=t1 + 2 * M1, every_s=0)
check("log: a decision whose old plan hasn't played out yet stays open", len(log3.open) == 1 and not log3.done)
log2.reset()
check("log: account reset keeps old records aside (renamed)", log2.finished() == [] and any("_reset_" in f.name for f in log2.DONE.parent.iterdir()))

# ---------- in the terminal ----------
T.HERE = Path(tempfile.mkdtemp())
bots = T.make_bots()
now = int(time.time() * 1000)
b5 = bots["b5"]
trade = dict(pos(entry_time=now - 20 * M1, risk_usd=100.0, fees=0.0, qty=100.0), stop=99.0, target=102.0)
b5.book.open.append(trade)
for c in T.C.ORDER:
    T.COIN[c]["loading"] = "test"                    # no candle judging in this test, only the live-price management
T.PaperBot._px.clear(); T.PaperBot._px["BTC"] = (time.time() + 60, 100.9)
for c in T.C.ORDER[1:]:
    T.PaperBot._px[c] = (time.time() + 60, None)
b5.step()
check("Breakeven's live stop move is written to its decision log (stop to breakeven)", any(x["kind"] == "stop_to_be" and x["rule"] == "Project + Breakeven"
      for x in b5.decisions.open), [x["kind"] for x in b5.decisions.open])
live = _setup.practice_candles(days=2, start_price=100)
ctx = V.Context(live); i = len(live) - 1
b2 = bots["b2"]
b2.book.open.append(dict(pos(entry_time=now - 60 * M1, risk_usd=100.0, fees=0.0, qty=100.0, setup="VWAP")))
b2.manage_open("BTC", ctx, i, now, 100.6)
check("a brain bot writes a 'hold' check when its trade first reaches +0.5R (once)", [x["kind"] for x in b2.decisions.open] == ["hold"]
      and b2.decisions.open[0]["features"].get("rsi5_against") is not None)
b2.manage_open("BTC", ctx, i, now + 300_000, 100.7)
check("...and not again at the same mark", len(b2.decisions.open) == 1)
b3 = bots["b3"]
b3.book.open.append(dict(pos(entry_time=now - 60 * M1, risk_usd=100.0, fees=0.0, qty=100.0)))
b3.manage_open("BTC", ctx, i, now, 101.2)
check("Project writes no decisions (no management, no brain - it's the control)", not b3.decisions.open and b3.brain is None)
check("the Learned Filter learns trade management from every Project-family bot's decision log (not VWAP's)",
      bots["b8"].brain.decision_logs == [bots[k].decisions for k in ("b3", "b4", "b5", "b6", "b7", "b8")])
src = open(_setup.ROOT / "terminal.py").read()
check("quiet: recording a decision never prints to the console", "def decide(" in src
      and "print(" not in src[src.index("def decide("):src.index("def hold_check(")])

# ---------- the Learned Filter managing a trade from those decisions ----------
class FakeLog:
    def __init__(self, recs): self.recs = recs
    def finished(self): return self.recs
rng = np.random.default_rng(2)
def drec(k, kind, value, r_now=0.8, side="long", **kw):
    x = dict(ver=M.SNAP_VER, bot="b5", t=T0 + k * H, done_t=T0 + k * H + H, kind=kind, value=float(value), side=side, coin="BTC",
             r_now=r_now, mins_in=40, to_stop_r=r_now + 1, to_target_r=2 - r_now, new_stop_r=0.0 if kind == "stop_to_be" else None,
             new_target_r=None, features={"trend": "with", "rsi5_against": 40.0})
    x.update(kw)
    return x
NOW = T0 + 1000 * H
lf = TB.LearnedFilter(FakeMemory := type("FM", (), {"finished": lambda self: []})(), X.LEARN.CONFIG)
lf.decision_logs = [FakeLog([drec(k, "stop_to_be", 0.5 + rng.normal(0, .3)) for k in range(80)] +
                            [drec(k + 80, "hold", rng.normal(0, .5)) for k in range(80)])]
op = pos(entry_time=NOW - 40 * M1, features={"trend": "with"})
act = lf.manage(op, 100.8, {"trend": "with", "rsi5_against": 40.0}, NOW)
check("manage: in moments like this, 'stop to breakeven' clearly helped -> it moves its stop to breakeven",
      act and act[0] == "move" and act[1] == 100.0 and act[2] is None and "worth" in act[3], act)
lf2 = TB.LearnedFilter(type("FM", (), {"finished": lambda self: []})(), X.LEARN.CONFIG)
lf2.decision_logs = [FakeLog([drec(k, "stop_to_be", rng.normal(0, 1)) for k in range(80)] + [drec(k + 80, "hold", rng.normal(0, 1)) for k in range(80)])]
check("manage: when no kind of decision clearly helped -> leaves the trade alone", lf2.manage(op, 100.8, {"trend": "with"}, NOW) is None)
lf3 = TB.LearnedFilter(type("FM", (), {"finished": lambda self: []})(), X.LEARN.CONFIG)
lf3.decision_logs = [FakeLog([drec(k, "hold", -0.6 + rng.normal(0, .3)) for k in range(120)])]
act = lf3.manage(op, 100.8, {"trend": "with"}, NOW)
check("manage: when holding at this point usually lost to closing -> it closes early", act and act[0] == "exit", act)
lf4 = TB.LearnedFilter(type("FM", (), {"finished": lambda self: []})(), X.LEARN.CONFIG)
lf4.decision_logs = [FakeLog([drec(k, "stop_to_be", 0.5, done_t=NOW + H) for k in range(120)])]
check("manage: decisions whose result came after now are never used (no look-ahead)", lf4.manage(op, 100.8, {}, NOW) is None)
check("manage: never moves a stop past the price", lf.manage(dict(op, stop=99.0), 99.9, {"trend": "with", "rsi5_against": 40.0}, NOW) is None)

# ---------- the brain's diary ----------
class Mem:
    def __init__(self, rows): self.rows = rows
    def finished(self): return self.rows
def out(k, result, trend):
    r = {"target": 1.68, "stop": -1.0}[result]
    return dict(coin="BTC", setup="REVERSAL", side="long", time=T0 + k * H, entry=100.0, stop=99.0, target=102.0, result=result, r=r,
                exit_time=T0 + k * H + H, features=dict(trend=trend), skip_kind="max_open", best=0.3, worst=0.3)
rows = [out(k, ("target" if k % 8 != 1 else "stop") if k % 2 else ("stop" if k % 10 else "target"), "with" if k % 2 else "against") for k in range(240)]
bp = Path(tempfile.mkdtemp()) / "z_brain.json"
br = TB.Brain(Mem(rows), cfg, path=bp)
br.refresh(NOW)
check("diary: notes each proven pattern the day it was proven, and when it started acting",
      any("learned: Higher-timeframe trend: with wins" in x["what"] for x in br.diary) and any("started acting" in x["what"] for x in br.diary), br.diary[:3])
br2 = TB.Brain(Mem(rows[:100] + [out(k, "target", "against") for k in range(240, 600)]), cfg, path=bp)
br2.refresh(NOW + 1)
check("diary: kept after a restart, and notes when a pattern stops holding up", any("stopped believing" in x["what"] for x in br2.diary)
      and len(br2.diary) > len(br.diary))
g = br.growth()
check("growth: memory size over time for the chart", g and g[-1][1] + g[-1][2] == 240)

# ---------- the Brain tab ----------
cl = []
for k in range(40):
    hit = k % 2 == 0
    cl.append(dict(coin="BTC", setup="REVERSAL", side="long", entry_time=T0 + k * H, exit_time=T0 + k * H + H, r=1.6 if hit else -1, pnl=1,
                   why="target" if hit else "stop", brain=dict(state="ready", p_target=0.55 if hit else 0.45), qty=1, entry=1, stop=1, target=1, fees=0))
bot = dict(key="b8", name="LF", start=1e4, equity=1e4, closed=cl, open=[], cfg=cfg,
           brain=dict(br.summary(), model=dict(state="checked", n=300, n_train=210, n_test=90, edge=0.1)))
proj = dict(key="b3", name="Project", start=1e4, equity=1e4, closed=cl[:20], open=[], cfg=cfg)
decs = [dict(bot="b5", rule="Project + Breakeven", kind="stop_to_be", value=-0.4 + 0.1 * (k % 3), t=T0 + k, coin="BTC") for k in range(40)]
dd = {x["key"]: x for x in J.dashboard([proj, bot], decisions=decs)["bots"]}
bt = dd["b8"]["brain_tab"]
check("Brain tab: stage, memory, what it learned (with the date), diary", bt["stage"] == "acting" and bt["memory"] == 240 and bt["learned"]
      and bt["learned"][0]["since"] and bt["diary"])
check("Brain tab: honesty table (what it said vs how often trades really hit) + accuracy score",
      [c["band"] for c in bt["calibration"]] == ["40-60%"] and abs(bt["calibration"][0]["hit"] - 0.5) < 1e-9 and abs(bt["brier"] - 0.2025) < 1e-9)
check("Brain tab: what each kind of decision was worth, with the luck verdict", bt["decisions"][0]["kind"] == "stop_to_be"
      and bt["decisions"][0]["verdict"] == "avoid" and bt["decisions"][0]["n"] == 40, bt["decisions"][0]["label"])
check("Brain tab: learning curve against Project", len(bt["curve"]["bot"]) == 40 and len(bt["curve"]["project"]) == 20)
check("Brain tab: Project has none (no brain)", "brain_tab" not in dd["b3"])
check("page: has the Brain tab", "'Brain'" in J.JOURNAL_PAGE and "brainView" in J.JOURNAL_PAGE and "Is it honest?" in J.JOURNAL_PAGE)
print(f"\n{sum(R)}/{len(R)} passed")
