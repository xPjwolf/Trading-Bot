"""Each bot's brain (trade_brain.py): uses its memory to skip setups that clearly lose, bank profits that similar
trades usually gave back, and estimate the odds of target / stop at entry. Lucky outcomes count half, nothing from
the future is used, it only acts once it has enough memory, and Project never gets one."""
import json, tempfile, time; from pathlib import Path; import _setup
import numpy as np
import trade_memory as M, trade_brain as TB, journal as J, strategy as S, strategy_vwap as V, project as P
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H = 3_600_000
T0 = 1_796_000_000_000
NOW = T0 + 1000 * H
cfg = P.CONFIG

class FakeMemory:
    def __init__(self, rows): self.rows = rows
    def finished(self): return [x for x in self.rows if x.get("r") is not None]

def out(k, result, trend="with", side="long", best=None, worst=None, exit_time=None, coin="BTC", **f):
    """One finished plain outcome (entry 100, stop 99, target 102)."""
    r = {"target": S.net_rr(100, 99, 102, cfg), "stop": -1.0, "time": 0.1}[result]
    feats = dict(trend=trend, rsi5_against=30 + (k % 7), delta_strength=1.0 + (k % 3) * 0.1, rr=1.68, hour_utc=k % 24, **f)
    return dict(coin=coin, setup="REVERSAL", side=side, time=T0 + k * H, start=T0 + k * H, entry=100.0, stop=99.0, target=102.0,
                result=result, r=r, exit_time=exit_time or T0 + k * H + H, features=feats, skip_kind="max_open",
                best=best if best is not None else (2.0 if result == "target" else 0.3),
                worst=worst if worst is not None else (1.0 if result == "stop" else 0.3))

def sig(side="long"):
    return S.Signal("REVERSAL", side, NOW, 100.0, 99.0 if side == "long" else 101.0, 102.0 if side == "long" else 98.0, {})

# ---------- learning: until 60 finished outcomes it only watches ----------
b = TB.Brain(FakeMemory([out(k, "stop", "against") for k in range(40)]), cfg)
ok, why, est = b.judge("BTC", sig(), dict(trend="against"), NOW)
check("learning: under 60 finished setups it takes everything and says it's learning", ok and est["state"] == "learning" and "40 of 60" in why, why)

# ---------- entry: skips what memory clearly says loses ----------
rows = []
for k in range(240):                                   # with the trend: 75% targets; against: 85% stops
    if k % 2:
        rows.append(out(k, "target" if k % 8 != 1 else "stop", "with"))
    else:
        rows.append(out(k, "stop" if k % 10 else "target", "against"))
b = TB.Brain(FakeMemory(rows), cfg)
ok, why, est = b.judge("BTC", sig(), dict(trend="against", rsi5_against=32, delta_strength=1.1, rr=1.68, hour_utc=5), NOW)
check("entry: a setup like ones that clearly lost is skipped, with the reason", not ok and why.startswith("the brain:"), why)
ok2, why2, est2 = b.judge("BTC", sig(), dict(trend="with", rsi5_against=32, delta_strength=1.1, rr=1.68, hour_utc=5), NOW)
check("entry: a setup like ones that clearly won is taken", ok2, why2)
check("estimate: odds of target / stop / time limit add up to 100%", abs(est2["p_target"] + est2["p_stop"] + est2["p_time"] - 1) < 1e-9)
check("estimate: high target odds for the winning kind, low for the losing kind", est2["p_target"] > 0.6 and est["p_target"] < 0.3,
      (round(est2["p_target"], 2), round(est["p_target"], 2)))
check("estimate: comes with a likely range and a plain sentence", est2["target_range"][0] < est2["p_target"] < est2["target_range"][1]
      and "most similar past setups" in est2["text"], est2["text"])
check("estimate: uses the 50 most similar setups", est2["similar"] == 50)
check("estimate: proven winning / losing conditions (Patterns tab rules) are listed", "Higher-timeframe trend: with" in est2["groups_take"]
      and "Higher-timeframe trend: against" in est["groups_avoid"], (est2["groups_take"], est["groups_avoid"]))

rng = np.random.default_rng(1)
flip = [out(k, "target" if rng.random() < 0.37 else "stop", "with") for k in range(300)]   # roughly break-even
b2 = TB.Brain(FakeMemory(flip), cfg)
ok, why, est = b2.judge("BTC", sig(), dict(trend="with", rsi5_against=32), NOW)
check("entry: around break-even (could be luck) -> it does NOT skip", ok, (why, round(est["avg_r"], 2), round(est["avg_hi"], 2)))

# ---------- no look-ahead: only outcomes finished before the decision ----------
future = [out(k, "stop", "against", exit_time=NOW + H) for k in range(300)]
b3 = TB.Brain(FakeMemory(rows[:50] + future), cfg)
ok, why, est = b3.judge("BTC", sig(), dict(trend="against"), NOW)
check("no look-ahead: outcomes that finish after the decision are ignored", ok and est["state"] == "learning" and est["memory"] == 50, why)

# ---------- luck filter ----------
check("luck: a win that came within 30% of its stop counts half", TB.luck_weight(out(0, "target", worst=0.8)) == 0.5
      and TB.luck_weight(out(0, "target", worst=0.2)) == 1.0)
check("luck: a loss that got 70% of the way to its target counts half", TB.luck_weight(out(0, "stop", best=1.5)) == 0.5
      and TB.luck_weight(out(0, "stop", best=0.5)) == 1.0)
lucky = [out(k, "target", "with", worst=0.9) if k % 2 else out(k, "stop", "with") for k in range(120)]   # half lucky wins
e_l = TB.Brain(FakeMemory(lucky), cfg).estimate("BTC", "REVERSAL", "long", dict(trend="with"), NOW)
check("luck: lucky wins pull the target odds down (half weight)", e_l["p_target"] < 0.45 and e_l["lucky"] > 0, round(e_l["p_target"], 2))

# ---------- exit: bank profit when similar trades that got this far usually came back ----------
give_back = [out(k, "stop", "with", best=1.6) for k in range(150)] + [out(k + 150, "target", "with") for k in range(30)]
pos = dict(coin="BTC", setup="REVERSAL", side="long", entry=100.0, stop=99.0, target=102.0, features=dict(trend="with", rsi5_against=32))
be = TB.Brain(FakeMemory(give_back), cfg)
why = be.exit_check(pos, 101.2, NOW)
check("exit: at +1.2R, when most similar trades that got that far still hit the stop -> bank it", why and "banked" in why, why)
check("exit: not before +0.5R", be.exit_check(pos, 100.3, NOW) is None)
keep = [out(k, "target", "with") for k in range(150)] + [out(k + 150, "stop", "with", best=1.6) for k in range(30)]
check("exit: when similar trades that got this far usually reached the target -> keep holding",
      TB.Brain(FakeMemory(keep), cfg).exit_check(pos, 101.2, NOW) is None)
short = dict(pos, side="short", stop=101.0, target=98.0)
check("exit: works for shorts (profit measured the other way)", be.exit_check(short, 101.2, NOW) is None)
check("exit: a trade with no snapshot is left alone", be.exit_check(dict(pos, features=None), 101.2, NOW) is None)

# ---------- wired into the bots ----------
T.HERE = Path(tempfile.mkdtemp())
bots = T.make_bots()
check("Project has NO brain (it's the control group)", bots["b3"].brain is None)
check("every other bot has a brain", all(bots[k].brain is not None for k in ("b2", "b4", "b5", "b6", "b7", "b8")))
src = open(_setup.ROOT / "terminal.py").read()
check("terminal: the brain's odds are saved on the trade (for the review)", 'pos["brain"] = est' in src)
check("terminal: the brain is asked only when the account could take the trade", "self.book.can_open(sig, coin) and self.brain is not None" in src)
check("terminal: a brain error never stops the bot (it just trades on its rules)", "the brain must never stop the bot from trading" in src)
check("terminal: taken setups are followed the plain way too, so the brain learns from every setup",
      'self.memory.add(coin, sig, "taken", "taken", feats' in src)
check("journal: a brain skip has its own reason on the Signals tab", J.skip_kind("the brain: the 50 most similar ...") == "brain"
      and "brain" in dict(J.SKIP_KINDS))
check("journal: Patterns don't count taken trades twice", J.pattern_rows([], [dict(out(1, "target"), skip_kind="taken")]) == [])

# end to end with a planted memory: the brain skips a losing kind of setup, and puts its odds on a trade it takes
class FakeRules:
    class Context(V.Context):
        def evaluate(self, i):
            c = float(self.c[i])
            return [S.Signal("VWAP", "long", int(self.t5[i]) + 300_000, c, c * 0.99, c * 1.02, {})]
now = int(time.time() * 1000)
last = (now // 300_000) * 300_000 - 300_000
live = _setup.practice_candles(days=3)
live["timestamp"] = live["timestamp"] - int(live["timestamp"].iloc[-1]) + last
T.COIN["BTC"]["candles"].update({"5m": live, "15m": live, "1h": live, "4h": live, "1m": None})
T.COIN["BTC"]["loading"], T.COIN["BTC"]["fresh_at"] = None, now + 10_000
price = float(live["close"].iloc[-1])
T.PaperBot._px["BTC"] = (time.time() + 60, price)
def fresh_bot(result):
    b = T.PaperBot("bb" + result, "Brainy", FakeRules, dict(V.CONFIG, max_open=2), ("VWAP",), f"brain_{result}.json",
                   needs_futures=False, brain=True)
    for cn in T.C.ORDER:
        if cn != "BTC":
            b.per[cn]["last_eval"] = 1 << 60
    with b.lock:                                       # find the setup's own numbers, then plant 120 like it
        ctx, i = b.context("BTC", last, None)
        f = M.features(ctx, i, ctx.evaluate(i)[0])
    b.memory.done = [dict(out(k, result, side="long"), setup="VWAP", features=dict(f)) for k in range(120)]
    return b
bl = fresh_bot("stop")
with bl.lock:
    bl.step_coin("BTC", now, price)
check("end to end: memory full of losers like this setup -> the brain skips it (and keeps following it as a shadow)",
      not bl.book.open and bl.funnel["coins"]["BTC"]["skips"].get("brain") == 1
      and any(x["skip_kind"] == "brain" for x in bl.memory.open), bl.signals[-1].get("skip"))
bw = fresh_bot("target")
with bw.lock:
    bw.step_coin("BTC", now, price)
t = bw.book.open[0] if bw.book.open else {}
check("end to end: memory full of winners like this setup -> it trades, with the brain's odds on the trade",
      t.get("brain", {}).get("state") == "ready" and t["brain"]["p_target"] > 0.9, t.get("brain", {}).get("text"))
T.BOTS.clear(); T.BOTS.update({"bw": bw, "b3": bots["b3"]})
d = {b["key"]: b for b in T.journal_data()["bots"]}
check("dashboard: each bot's brain summary (Project: none)", d["bw"]["brain"]["ready"] and d["b3"]["brain"] is None)
check("dashboard: the brain's odds aren't sent with every trade row (only in the trade review)",
      all("brain" not in x for x in d["bw"]["open"]))
det = T.trade_detail("bw", J.trade_id(t))
check("trade review: the trade carries the brain's estimate", det["trade"]["brain"]["p_target"] > 0.9)
page = J.JOURNAL_PAGE
check("page: trade review shows the estimate; Bot detail shows the brain (and says Project has none)",
      "brainBox(x)" in page and "Reaches target" in page and "No brain: Project is the control group" in page)
print(f"\n{sum(R)}/{len(R)} passed")
