"""The Learned Filter (b8): a Project copy whose brain learns from its own AND Project's taken + skipped setups, only
trusts its model after checking it on newer data it never trained on, and decides where to enter (wait for a better
price) and where to put the stop and target - only when that beats the plan beyond luck in the older and newer half."""
import tempfile, time; from pathlib import Path; import _setup
import numpy as np
import trade_memory as M, trade_brain as TB, journal as J, strategy as S, strategy_vwap as V, project as P, project_clones as X
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H = 3_600_000
T0 = 1_796_000_000_000
NOW = T0 + 2000 * H
cfg = X.LEARN.CONFIG

class FakeMemory:
    def __init__(self, rows): self.rows = rows
    def finished(self): return [x for x in self.rows if x.get("r") is not None]

def out(k, result, best=None, worst=None, coin="BTC", **f):
    r = {"target": S.net_rr(100, 99, 102, cfg), "stop": -1.0, "time": 0.0}[result]
    feats = dict(trend="with", rsi5_against=40.0, delta_strength=1.0, rr=1.68, hour_utc=10)
    feats.update(f)
    return dict(coin=coin, setup="REVERSAL", side="long", time=T0 + k * H, start=T0 + k * H, entry=100.0, stop=99.0, target=102.0,
                result=result, r=r, exit_time=T0 + k * H + H, features=feats, skip_kind="max_open",
                best=best if best is not None else (2.0 if result == "target" else 0.2),
                worst=worst if worst is not None else (1.0 if result == "stop" else 0.1))
sig = S.Signal("REVERSAL", "long", NOW, 100.0, 99.0, 102.0, {})

# ---------- set-up: a Project copy with Project's exact rules ----------
check("Learned Filter is a Project copy with Project's exact rules", issubclass(X.LEARN.Context, P.Context) and "_judge" not in X.LEARN.Context.__dict__
      and all(cfg[k] == P.CONFIG[k] for k in P.CONFIG), X.LEARN.NAME)
T.HERE = Path(tempfile.mkdtemp())
bots = T.make_bots()
check("the terminal runs it as b8, with the harder-working brain", isinstance(bots["b8"].brain, TB.LearnedFilter))
check("it reads Project's memory too and every copy's memory (read only) plus past trades it studied, and Project still has no brain",
      bots["b8"].brain.others[:5] == [bots[k].memory for k in ("b3", "b4", "b5", "b6", "b7")] and bots["b8"].past in bots["b8"].brain.others and bots["b3"].brain is None)
check("its own paper account file", bots["b8"].FILE.name == "project_learned_filter_account.json")

# ---------- memory: its own + Project's, each setup once ----------
mine, project = [out(k, "target") for k in range(30)], [out(k, "target") for k in range(20, 80)]
lf = TB.LearnedFilter(FakeMemory(mine), cfg, [FakeMemory(project)])
lf.refresh(NOW)
check("memory: its own + Project's setups, the same setup counted once", len(lf.rows) == 80, len(lf.rows))

# ---------- the model: trusted only if it beats a plain guess on newer data ----------
rng = np.random.default_rng(5)
good = []
for k in range(400):
    rs = float(rng.uniform(0, 100))
    win = rng.random() < (0.85 if rs < 50 else 0.15)
    good.append(out(k, "target" if win else "stop", rsi5_against=rs, delta_strength=float(rng.normal(1, .3))))
lg = TB.LearnedFilter(FakeMemory(good), cfg)
lg.refresh(NOW)
check("model: a real pattern is learned and passes the check on newer data", lg.model["state"] == "checked" and lg.model["edge"] > 0.1, lg.model)
p_lo = lg.p_model("BTC", "REVERSAL", "long", dict(trend="with", rsi5_against=20, delta_strength=1.0, rr=1.68, hour_utc=10))
p_hi = lg.p_model("BTC", "REVERSAL", "long", dict(trend="with", rsi5_against=80, delta_strength=1.0, rr=1.68, hour_utc=10))
check("model: high odds where setups won, low where they lost", p_lo > 0.6 and p_hi < 0.4, (round(p_lo, 2), round(p_hi, 2)))
pl = lg.plan("BTC", sig, dict(trend="with", rsi5_against=85, delta_strength=1.0, rr=1.68, hour_utc=10), NOW)
check("entry: skips when the checked model expects a loss", not pl["take"] and "checked model" in pl["reason"], pl["reason"])
pl = lg.plan("BTC", sig, dict(trend="with", rsi5_against=15, delta_strength=1.0, rr=1.68, hour_utc=10), NOW)
check("entry: takes when it expects a win, with the model's odds on the estimate", pl["take"] and pl["est"]["p_model"] > 0.6, pl["reason"])
noise = [out(k, "target" if rng.random() < 0.4 else "stop", rsi5_against=float(rng.uniform(0, 100))) for k in range(400)]
ln = TB.LearnedFilter(FakeMemory(noise), cfg)
ln.refresh(NOW)
check("model: on pure noise it is NOT trusted (no better than guessing on newer data)", ln.model["state"] != "checked"
      and ln.p_model("BTC", "REVERSAL", "long", dict(rsi5_against=10)) is None, ln.model)
check("model: waits for 100 setups before training", TB.LearnedFilter(FakeMemory(good[:80]), cfg).estimate("BTC", "REVERSAL", "long", {}, NOW)
      and (lambda b: (b.refresh(NOW), b.model["state"])[1])(TB.LearnedFilter(FakeMemory(good[:80]), cfg)) == "learning")

# ---------- where to enter: wait for a better price when memory says it usually comes ----------
pull = [out(k, "target", worst=0.35) if k % 5 < 3 else out(k, "stop") for k in range(200)]   # winners dip 0.35R first
lp = TB.LearnedFilter(FakeMemory(pull), cfg)
pl = lp.plan("BTC", sig, dict(trend="with", rsi5_against=40.0, delta_strength=1.0, rr=1.68, hour_utc=10), NOW)
check("entry placement: winners that dipped 0.35R first -> wait for a 0.3R better price", pl["take"] and pl["depth_r"] == 0.3, (pl["depth_r"], pl["note"]))
check("entry placement: says how often similar setups gave that price", "of the time" in pl["note"] and pl["est"].get("plan_note"), pl["note"])
straight = [out(k, "target", worst=0.05) if k % 5 < 3 else out(k, "stop") for k in range(200)]
pl = TB.LearnedFilter(FakeMemory(straight), cfg).plan("BTC", sig, dict(trend="with", rsi5_against=40.0, rr=1.68, hour_utc=10), NOW)
check("entry placement: winners that never dipped -> enter at once (waiting would miss them)", pl["depth_r"] == 0.0, pl["note"])

# ---------- where to exit: closer target when losers usually got most of the way first ----------
near = [out(k, "stop", best=1.7) if k % 2 else out(k, "target", worst=0.0) for k in range(200)]   # losers got 85% there
pl = TB.LearnedFilter(FakeMemory(near), cfg).plan("BTC", sig, dict(trend="with", rsi5_against=40.0, rr=1.68, hour_utc=10), NOW)
check("exit placement: losers that got 85% of the way first -> target at 80% of the planned distance",
      pl["target_frac"] == 0.8 and pl["depth_r"] == 0.0 and pl["stop_frac"] == 1.0, (pl["depth_r"], pl["stop_frac"], pl["target_frac"]))
lpp = TB.LearnedFilter(FakeMemory(pull), cfg); lpp.refresh(NOW)
check("placement: fewer than 30 similar setups -> keeps the rules' entry, stop and target", lpp.placement(np.arange(20)) is None)
lucky_once = [(out(k, "target", worst=0.35) if k < 50 else out(k, "target", worst=0.0)) if k % 5 < 3 else out(k, "stop") for k in range(100)]
pl = TB.LearnedFilter(FakeMemory(lucky_once), cfg).plan("BTC", sig, dict(trend="with", rsi5_against=40.0, rr=1.68, hour_utc=10), NOW)
check("placement: an edge seen only in the older half isn't used (could be one lucky spell)", pl["depth_r"] == 0.0, pl["note"])

# ---------- the placed trade: only ever a better entry, a tighter stop, a closer target ----------
ps = T.PaperBot.placed(sig, dict(depth_r=0.3, stop_frac=0.8, target_frac=0.6, note="x"))
check("placement geometry (long): entry 0.3R lower, stop 80% of the distance, target 60%",
      abs(ps.entry - 99.7) < 1e-9 and abs(ps.stop - 99.2) < 1e-9 and abs(ps.target - 101.2) < 1e-9, (ps.entry, ps.stop, ps.target))
ss = S.Signal("REVERSAL", "short", NOW, 100.0, 101.0, 98.0, {})
ps = T.PaperBot.placed(ss, dict(depth_r=0.2, stop_frac=1.0, target_frac=0.8, note="x"))
check("placement geometry (short): mirrored", abs(ps.entry - 100.2) < 1e-9 and ps.stop == 101.0 and abs(ps.target - 98.4) < 1e-9)
check("placement: the rules' plan is kept on the trade's reasons", "planned" in T.PaperBot.placed(sig, dict(depth_r=0.1, stop_frac=1.0, target_frac=1.0, note="x")).reasons)

# ---------- in the terminal: waiting for the better entry ----------
class FakeRules:
    NAME, SETUPS, CONFIG = "LF test", ("VWAP",), dict(V.CONFIG, max_open=2, lf_wait_min=30)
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
def lf_bot(name):
    b = T.PaperBot("b8x", "LF", FakeRules, FakeRules.CONFIG, ("VWAP",), f"{name}.json", needs_futures=False, brain="learned")
    for cn in T.C.ORDER:
        if cn != "BTC":
            b.per[cn]["last_eval"] = 1 << 60
    with b.lock:
        ctx, i = b.context("BTC", last, None)
        f = M.features(ctx, i, ctx.evaluate(i)[0])
    b.memory.done = [dict(r, setup="VWAP", features=dict(f), entry=100.0, stop=99.0, target=102.0) for r in pull]
    return b
T.PaperBot._px["BTC"] = (time.time() + 60, price)
b = lf_bot("lf_fill")
with b.lock:
    b.step_coin("BTC", now, price)
check("terminal: memory says wait -> no trade yet, an entry is waiting 0.3R lower", not b.book.open and len(b.waiting) == 1
      and abs(b.waiting[0]["sig"].entry - price * (1 - 0.003)) < 1e-6 * price, [w["sig"].entry for w in b.waiting])
lim = b.waiting[0]["sig"].entry
with b.lock:
    b.check_waiting(now + 60_000, {"BTC": price})
check("terminal: price hasn't come back yet -> still waiting", len(b.waiting) == 1 and not b.book.open)
with b.lock:
    b.check_waiting(now + 120_000, {"BTC": lim * 0.9999})
t = b.book.open[0] if b.book.open else {}
check("terminal: price reaches the better entry -> filled there, with its snapshot and the brain's odds",
      t and abs(t["entry"] - lim * 0.9999) < lim * 0.001 and t.get("features") and t.get("brain", {}).get("state") == "ready" and not b.waiting,
      {k: t.get(k) for k in ("entry", "stop", "target")})
check("terminal: the filled setup is labelled 'taken' in memory (so it isn't counted twice on Patterns)",
      any(x["skip_kind"] == "taken" for x in b.memory.open))
b2 = lf_bot("lf_stop")
with b2.lock:
    b2.step_coin("BTC", now, price)
    b2.check_waiting(now + 60_000, {"BTC": price * 0.985})
check("terminal: price hits the stop before the better entry -> cancelled, counted as 'unfilled'", not b2.waiting and not b2.book.open
      and b2.funnel["coins"]["BTC"]["skips"].get("unfilled") == 1 and "reached the stop" in b2.events[-1]["text"])
b3 = lf_bot("lf_expire")
with b3.lock:
    b3.step_coin("BTC", now, price)
    b3.check_waiting(now + 31 * 60_000, {"BTC": price * 1.001})
check("terminal: the better entry never comes within 30 min -> cancelled", not b3.waiting and not b3.book.open
      and "never came" in b3.events[-1]["text"])
check("journal: 'waited for a better entry' has its own line on the Signals tab", "unfilled" in dict(J.SKIP_KINDS))
check("page: the Learned Filter has its own tab and chart markers", 'data-b="b8"' in T.PAGE if hasattr(T, "PAGE") else
      'data-b="b8"' in open(_setup.ROOT / "terminal.py").read())
check("page: Bot detail explains whether its model passed the check", "Model: checked" in J.JOURNAL_PAGE and "never saw" in J.JOURNAL_PAGE)
print(f"\n{sum(R)}/{len(R)} passed")
