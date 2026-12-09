"""An opposite signal while a trade is open on the same coin: the bot's brain compares (close the open trade now +
take the new one) with (keep the open trade) from its memory, and either switches - opens the new trade, then closes
the old one - or keeps the open trade and skips the new one. Trades opened before this rule are left alone."""
import time; import _setup
import trade_memory as M, trade_brain as TB, strategy as S, strategy_vwap as V, project as P, project_clones as X
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H = 3_600_000
T0 = 1_796_000_000_000
cfg = P.CONFIG

class FakeMemory:
    def __init__(self, rows): self.rows = rows
    def finished(self): return [x for x in self.rows if x.get("r") is not None]

def out(k, result, side, best, worst, feats):
    r = {"target": S.net_rr(100, 99, 102, cfg), "stop": -1.0, "time": 0.1}[result]
    return dict(coin="BTC", setup="VWAP", side=side, time=T0 + k * H, start=T0 + k * H, entry=100.0, stop=99.0, target=102.0,
                result=result, r=r, exit_time=T0 + k * H + H, features=dict(feats), skip_kind="max_open", best=best, worst=worst)

# ---------- reward:risk: 0.45R after costs is the floor on every bot ----------
check("Project and its copies need only 0.45R after costs (was 1.5)", P.CONFIG["min_rr"] == 0.45 and
      all(r.CONFIG["min_rr"] == 0.45 for _, r, *_ in X.CLONES), P.CONFIG["min_rr"])
check("VWAP needs only 0.45R (was 1.2)", V.CONFIG["min_rr"] == 0.45)
check("Trendlines / Floors level plans: 0.45R floor (was 1.0)", X.TREND.CONFIG["tl_min_rr"] == 0.45 and X.FLOOR.CONFIG["fc_min_rr"] == 0.45)
check("Smart Exits never pulls a target closer than 0.45R either", X.SMART.CONFIG["se_min_pull_r"] == 0.45)
check("Project's target is 1:1 after costs", P.CONFIG["default_rr"] == 1.0 and not P.CONFIG["target_at_levels"])
b = S.Book(10_000.0, cfg, P.SETUPS)
s05 = S.Signal("REVERSAL", "long", 0, 100.0, 99.0, 100.0 + 0.7, {})
check("a trade paying well under 1R after costs can now be entered", S.net_rr(100.0, 99.0, 100.7, cfg) < 1.0 and b.enter(s05, 100.0, 0, "BTC") is not None,
      round(S.net_rr(100.0, 99.0, 100.7, cfg), 2))
s03 = S.Signal("REVERSAL", "long", 0, 100.0, 99.0, 100.4, {})
check("...but under 0.45R after costs is still refused", S.Book(10_000.0, cfg, P.SETUPS).enter(s03, 100.0, 0, "BTC") is None)

import numpy as np, backtest as B
class Gate3:
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None): return (t // 300_000) % 3 == 0, {"mode": "normal", "15m_rsi": "stub"}
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
rng = np.random.default_rng(7)
pc = P.Context(c5, c15, c1h, c4h, delta={int(t): float(rng.normal(0, 30)) for t in c5.timestamp}, timing=Gate3(), armed={}, cfg=P.CONFIG)
psig = [s for i in range(len(c5) - 1500, len(c5)) for s in pc.evaluate(i)]
prr = [S.net_rr(s.entry, s.stop, s.target, cfg) for s in psig]
check("Project's entries all aim for exactly 1:1 after costs", psig and all(abs(x - 1.0) < 1e-6 for x in prr),
      (len(psig), round(min(prr), 4), round(max(prr), 4)))
sc = X.SMART.CONFIG                                   # the band lives on Smart Exits now
ps = P.Context(c5, c15, c1h, c4h, delta={int(t): float(np.random.default_rng(7).normal(0, 30)) for t in c5.timestamp}, timing=Gate3(), armed={}, cfg=sc)
ssig = [s for i in range(len(c5) - 1500, len(c5)) for s in ps.evaluate(i)]
srr = [S.net_rr(s.entry, s.stop, s.target, sc) for s in ssig]
check("Smart Exits' entries aim for 1:1, give or take 0.2R", ssig and all(abs(x - 1.0) <= 0.2 + 1e-9 for x in srr),
      (len(ssig), round(min(srr), 2), round(max(srr), 2)))
check("...most are exactly 1:1, some sit at a 1h+ level inside the band", sum(abs(x - 1) < 1e-6 for x in srr) > len(srr) / 2
      and any(abs(x - 1) > 1e-6 for x in srr), (sum(abs(x - 1) < 1e-6 for x in srr), len(srr)))
lv = [(101.1, "1h swing high"), (101.8, "4h swing high")]
t1, n1 = P.band_target(100.0, 99.0, "long", lv, sc)
check("band: a level giving 0.8-1.2R is the target", n1 == "1h swing high" and 0.8 <= S.net_rr(100.0, 99.0, t1, sc) <= 1.2,
      round(S.net_rr(100.0, 99.0, t1, sc), 2))
t2, n2 = P.band_target(100.0, 99.0, "long", [(101.8, "4h swing high"), (100.5, "x")], sc)
check("band: no level inside it -> exactly 1:1", n2 is None and abs(S.net_rr(100.0, 99.0, t2, sc) - 1) < 1e-9)
t3, n3 = P.band_target(100.0, 101.0, "short", [(99.1, "a"), (98.95, "b")], sc)
check("band: shorts too, the level closest to 1:1 wins", n3 == "b" and abs(S.net_rr(100.0, 101.0, t3, sc) - 1) < 0.2, (n3, round(S.net_rr(100.0, 101.0, t3, sc), 2)))
check("band: 0 turns it off (always exactly 1:1)", P.band_target(100.0, 99.0, "long", lv, dict(sc, target_band=0.0))[1] is None)

# ---------- the comparison itself ----------
f = dict(trend="with", rsi5_against=32, delta_strength=1.1, rr=1.68, hour_utc=5)
def pos_long(feats=f, flip=True):
    bk = S.Book(10_000.0, V.CONFIG, ("VWAP",))
    p = bk.enter(S.Signal("VWAP", "long", T0, 100.5, 99.5, 102.5, {}), 100.5 / (1 + V.CONFIG["slippage_pct"] / 100), T0, "BTC")
    p.update(features=dict(feats), coin="BTC")
    if flip: p["flip_rules"] = True
    return p
p = pos_long()
new_short = S.Signal("VWAP", "short", T0 + 500 * H, 100.0, 101.0, 98.0, {})
now = T0 + 1000 * H
# memory A: longs that fell this far (half a stop) mostly kept falling; shorts like the new one mostly won
memA = [out(k, "stop", "long", 0.2, 1.0, f) for k in range(80)] + [out(k + 80, "target", "short", 2.0, 0.3, f) for k in range(80)]
bA = TB.Brain(FakeMemory(memA), V.CONFIG)
choice, why, nums = bA.compare("BTC", [p], 100.0, new_short, f, now)
check("memory says the open long is likely lost and the short likely wins -> switch", choice == "flip" and "switched" in why, why)
check("the numbers behind it are kept (close now + new trade vs keeping)", nums and nums["flip_r"] > nums["keep_r"] and nums["close_now_r"] < 0, nums)
# memory B: longs that dipped this far usually came back to the target; shorts like this usually lost
memB = [out(k, "target", "long", 2.0, 0.7, f) for k in range(80)] + [out(k + 80, "stop", "short", 0.2, 1.0, f) for k in range(80)]
bB = TB.Brain(FakeMemory(memB), V.CONFIG)
choice, why, nums = bB.compare("BTC", [p], 100.0, new_short, f, now)
check("memory says the open long usually recovers -> keep it, skip the short (a brain skip)", choice == "keep" and why.startswith("the brain:"), why)
bL = TB.Brain(FakeMemory(memA[:40]), V.CONFIG)
choice, why, _ = bL.compare("BTC", [p], 100.0, new_short, f, now)
check("still learning (under 60 outcomes) -> keeps the open trade", choice == "keep" and "still learning" in why, why)
thin = [out(k, "target", "short", 2.0, 0.3, f) for k in range(80)] + [out(k + 80, "stop", "long", 0.2, 0.1, f) for k in range(80)]
choice, why, _ = TB.Brain(FakeMemory(thin), V.CONFIG).compare("BTC", [p], 100.0, new_short, f, now)
check("too few similar trades ever got this far into a loss -> keeps the open trade", choice == "keep" and "not enough" in why, why)
check("no look-ahead: outcomes finishing after now are not used",
      TB.Brain(FakeMemory([dict(x, exit_time=now + H) for x in memA]), V.CONFIG).compare("BTC", [p], 100.0, new_short, f, now)[0] == "keep")
check("brain counts its switches and keeps", bA.stats["flips"] == 1 and bB.stats["kept"] == 1)

# ---------- end to end in the terminal ----------
class FakeRules:
    class Context(V.Context):
        def evaluate(self, i):
            c = float(self.c[i])
            return [S.Signal("VWAP", "short", int(self.t5[i]) + 300_000, c, c * 1.01, c * 0.98, {})]
now = int(time.time() * 1000)
last = (now // 300_000) * 300_000 - 300_000
live = _setup.practice_candles(days=3)
live["timestamp"] = live["timestamp"] - int(live["timestamp"].iloc[-1]) + last
T.COIN["BTC"]["candles"].update({"5m": live, "15m": live, "1h": live, "4h": live, "1m": None})
T.COIN["BTC"]["loading"], T.COIN["BTC"]["fresh_at"] = None, now + 10_000
price = float(live["close"].iloc[-1])
T.PaperBot._px["BTC"] = (time.time() + 60, price)

def bot(name, memory_kind, flip_rules=True):
    b = T.PaperBot(name, "Switcher", FakeRules, dict(V.CONFIG, max_open=3), ("VWAP",), f"flip_{name}.json",
                   needs_futures=False, brain=True)
    for cn in T.C.ORDER:
        if cn != "BTC":
            b.per[cn]["last_eval"] = 1 << 60
    with b.lock:
        ctx, i = b.context("BTC", last, None)
        fs = M.features(ctx, i, ctx.evaluate(i)[0])
    # an open long, half a stop under water (entry 0.5% above price, stop 0.5% under price)
    sg = S.Signal("VWAP", "long", last - 3 * 300_000, price * 1.005, price * 0.995, price * 1.03, {})
    p = b.book.enter(sg, price * 1.005 / (1 + V.CONFIG["slippage_pct"] / 100), now - 900_000, "BTC")
    p["features"] = dict(fs)
    if flip_rules:
        p["flip_rules"] = True
    good_short = memory_kind == "flip"
    b.memory.done = ([dict(out(k, "target" if good_short else "stop", "short", 2.0 if good_short else 0.2,
                               0.3 if good_short else 1.0, fs)) for k in range(80)] +
                     [dict(out(k + 80, "stop" if good_short else "target", "long", 0.2 if good_short else 2.0,
                               1.0 if good_short else 0.7, fs)) for k in range(80)])
    return b, p

bf, pl = bot("sw1", "flip")
with bf.lock:
    bf.step_coin("BTC", now, price)
sides = [x["side"] for x in bf.book.open]
check("end to end: switch -> the short is opened and the long is closed", sides == ["short"], sides)
cl = bf.book.closed[-1] if bf.book.closed else {}
check("end to end: the long closed at the price of the switch, saying why", cl.get("side") == "long" and cl.get("why") == "managed exit"
      and "switched" in cl.get("exit_note", ""), cl.get("exit_note"))
check("end to end: the new trade is marked for the switch rule", bf.book.open and bf.book.open[0].get("flip_rules"))
check("end to end: the activity log tells the story", any("to switch to the short" in e["text"] for e in bf.events), [e["text"][:80] for e in bf.events[-3:]])
check("end to end: the switch is written to the decision log (for the learning)", any(x.get("kind") == "exit" for x in bf.decisions.open),
      len(bf.decisions.open))

bk, pk = bot("sw2", "keep")
with bk.lock:
    bk.step_coin("BTC", now, price)
check("end to end: keep -> the long stays open, the short is skipped as a brain skip",
      [x["side"] for x in bk.book.open] == ["long"] and bk.funnel["coins"]["BTC"]["skips"].get("brain") == 1, bk.signals[-1].get("skip"))

bo, po = bot("sw3", "flip", flip_rules=False)
with bo.lock:
    bo.step_coin("BTC", now, price)
check("end to end: a trade opened before this rule is left alone (the short opens beside it, as before)",
      sorted(x["side"] for x in bo.book.open) == ["long", "short"], [x["side"] for x in bo.book.open])
print(f"\n{sum(R)}/{len(R)} passed")
