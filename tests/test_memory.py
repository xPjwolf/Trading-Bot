"""The bots' memory (trade_memory.py + the dashboard's Patterns tab): each setup's numbers are recorded with no peeking
at later candles, skipped setups are followed as "shadow trades" to see what would have happened, and the pattern
report only calls a group a winner or loser when it's clearly beyond luck."""
import json, tempfile, time; from pathlib import Path; import _setup
import numpy as np, pandas as pd
import trade_memory as M, journal as J, strategy as S, project as P, strategy_vwap as V, fetch_candles as fc
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M1, M5, H = 60_000, 300_000, 3_600_000
cfg = P.CONFIG

# ---------- the snapshot: numbers from closed candles only ----------
c5 = _setup.practice_candles(days=20)
frames = {tf: fc.resample(c5, ms) for tf, ms in (("15m", 3 * M5), ("1h", 12 * M5), ("4h", 48 * M5))}
rng = np.random.default_rng(3)
delta = {int(t): float(v) for t, v in zip(c5["timestamp"], rng.normal(0, 50, len(c5)))}
def ctx_until(i):
    """A Project context built only from what had closed by the end of 5m candle i."""
    t_end = int(c5["timestamp"].iloc[i]) + M5
    cut = {tf: f[f["timestamp"] + ms <= t_end] for (tf, f), ms in zip(frames.items(), (3 * M5, 12 * M5, 48 * M5))}
    d = {k: v for k, v in delta.items() if k <= int(c5["timestamp"].iloc[i])}
    return P.Context(c5.iloc[:i + 1], cut["15m"], cut["1h"], cut["4h"], delta=d, cfg=cfg)
full = P.Context(c5, *frames.values(), delta=delta, cfg=cfg)
i = 4000
t_close = int(c5["timestamp"].iloc[i]) + M5
px = float(c5["close"].iloc[i])
reasons = dict(kind="reversal", origin="1h swing low 59,000", mode="RANGE", waited="25 min",
               **{"15m_rsi": "RSI 24->31: 1.75 pts/candle >= needed 1.40 (learned 1.40 from 30 reversals, London)"})
long_sig = S.Signal("REVERSAL", "long", t_close, px, px * 0.99, px * 1.02, reasons)
short_sig = S.Signal("REVERSAL", "short", t_close, px, px * 1.01, px * 0.98, {})
f_full = M.features(full, i, long_sig)
f_cut = M.features(ctx_until(i), i, long_sig)
check("snapshot: has the main numbers (RSI, delta, trend, move, stop, volume, volatility, session)",
      all(k in f_full for k in ("rsi5_against", "delta_strength", "trend", "move_1h_atr1h", "stop_atr1h", "volume_ratio",
                                "volatility", "hour_utc", "rr", "candle_body")), sorted(f_full))
check("snapshot: NO look-ahead - the same numbers whether or not later candles exist", f_full == f_cut,
      {k: (f_full.get(k), f_cut.get(k)) for k in set(f_full) | set(f_cut) if f_full.get(k) != f_cut.get(k)})
f_short = M.features(full, i, short_sig)
check("snapshot: side-relative (5m RSI flipped for shorts, delta and move signs flip)",
      abs(f_full["rsi5_against"] + f_short["rsi5_against"] - 100) < 1e-6
      and abs(f_full["delta_strength"] + f_short["delta_strength"]) < 1e-6 and abs(f_full["move_1h_atr1h"] + f_short["move_1h_atr1h"]) < 1e-6)
check("snapshot: reads the learned RSI turn, range mode, level type and wait from the setup's reasons",
      f_full["rsi15_margin"] == 1.25 and f_full["rsi15_extreme"] == 76 and f_full["mode"] == "range"
      and f_full["level"] == "1h swing level" and f_full["waited_min"] == 25, f_full)
fv = M.features(V.Context(c5), i, long_sig)
check("snapshot: works for VWAP Reversion too (fewer numbers, no crash)", "rsi5_against" in fv and "trend" not in fv, sorted(fv))
check("snapshot: a broken setup never stops the bot (error noted instead)", "error" in T.PaperBot.features_of(None, 0, None, None))
check("snapshot: plain JSON numbers", json.loads(json.dumps(f_full)) == f_full)

# ---------- shadow trades: what a skipped setup would have done ----------
c = dict(cfg, max_hold_h=2)
def bars(prices, t0=0):
    """1m candles from (high, low, close) tuples."""
    return pd.DataFrame([dict(timestamp=t0 + k * M1, open=cl, high=h, low=l, close=cl, volume=1) for k, (h, l, cl) in enumerate(prices)])
def sh(side="long", entry=100.0, stop=99.0, target=102.0, start=0):
    return dict(coin="BTC", setup="REVERSAL", side=side, time=start, start=start, entry=entry, stop=stop, target=target)
cost = M._cost(100.0, c)
x = sh(); done = M.follow(x, bars([(100.5, 99.5, 100), (102.1, 100, 102)]), c, now=10 * M1)
check("shadow: reaching the target = the planned reward after costs", done and x["result"] == "target"
      and abs(x["r"] - S.net_rr(100, 99, 102, c)) < 1e-3, x)
x = sh(); M.follow(x, bars([(100.5, 98.9, 99)]), c, now=10 * M1)
check("shadow: reaching the stop = -1R (fees and slippage included)", x["result"] == "stop" and abs(x["r"] + 1) < 1e-3, x)
x = sh(); M.follow(x, bars([(102.5, 98.5, 100)]), c, now=10 * M1)
check("shadow: a candle touching BOTH stop and target counts as the stop (cautious)", x["result"] == "stop")
x = sh("short", 100, 101, 98); M.follow(x, bars([(100.2, 97.9, 98)]), c, now=10 * M1)
check("shadow: shorts work the same way", x["result"] == "target" and x["r"] > 1)
x = sh(); M.follow(x, bars([(100.5, 99.5, 100.4)] * 130), c, now=200 * M1)
check("shadow: time limit closes it at that candle's close", x["result"] == "time" and x["exit_time"] == 120 * M1
      and abs(x["r"] - (0.4 - cost) / (1 + cost)) < 1e-6, x)
x = sh(start=5 * M1); M.follow(x, bars([(103, 98, 100)] * 5 + [(100.5, 99.5, 100)] * 3), c, now=8 * M1)
check("shadow: candles from before it was skipped are never used", "result" not in x and x["checked_to"] == 8 * M1, x)
x = sh(); r = M.follow(x, bars([(100.5, 99.5, 100), (103, 100, 102)]), c, now=M1 + 30_000)
check("shadow: a 1m candle still forming is not used", not r and "result" not in x)
check("shadow: best and worst points are tracked", x.get("best") == 0.5 and x.get("worst") == 0.5, x)

# ---------- the memory file: add, follow, restart, reset ----------
tmp = Path(tempfile.mkdtemp())
acct = tmp / "paper" / "test_account.json"
mem = M.SetupMemory(acct, c)
sig = S.Signal("REVERSAL", "long", 0, 100.0, 99.0, 102.0, {})
check("memory: a skipped setup starts being followed", mem.add("BTC", sig, "already 4 trades open (max 4 across all coins)", "max_open",
                                                               {"rr": 1.8}, "abc123", price=100.0, now=0) and len(mem.open) == 1)
check("memory: the same setup isn't added twice", not mem.add("BTC", sig, "x", "max_open", {}, price=100.0, now=0))
check("memory: a setup whose price was already past its stop isn't followed", not mem.add("ETH", sig, "x", "moved", {}, price=98.5, now=0))
check("memory: its entry is the live price when the bot judged it", mem.open[0]["entry"] == 100.0 and mem.open[0]["skip_kind"] == "max_open")
n = mem.step({"BTC": bars([(100.5, 99.5, 100), (102.5, 100, 102)])}, now=10 * M1, every_s=0)
check("memory: finished shadow trades are written to their own file", n == 1 and not mem.open and len(mem.DONE.read_text().splitlines()) == 1)
mem2 = M.SetupMemory(acct, c)
check("memory: they're read back after a restart", len(mem2.finished()) == 1 and mem2.finished()[0]["result"] == "target")
check("memory: nothing written into the account file itself", not acct.exists())
mem2.reset()
check("memory: account reset keeps the old history aside (renamed, not deleted)", mem2.finished() == [] and not mem2.DONE.exists()
      and any("_reset_" in p.name for p in mem2.DONE.parent.iterdir()))

# ---------- the pattern report: strict about luck ----------
T0 = 1_796_000_000_000
rows, k = [], 0
def add(n, r_fn, **f):
    global k
    for j in range(n):
        rows.append(dict(f=dict(f), r=r_fn(j), t=T0 + k * H, shadow=j % 3 == 0, coin="BTC", setup="REVERSAL", side="long")); k += 1
# interleave groups over time so each spans both halves
for blk in range(10):
    add(8, lambda j: 1.5 if j % 4 else -1.0, trend="with")           # +0.875R avg -> real edge
    add(8, lambda j: -1.0 if j % 4 else 1.5, trend="against")        # -0.375R avg -> real loser
    add(1, lambda j: 2.0, trend="unclear")                           # too few
rep = J.pattern_report(sorted(rows, key=lambda z: z["t"]))
g = {x["name"]: x for x in next(f for f in rep["features"] if f["key"] == "trend")["groups"]}
check("patterns: a group clearly making money is 'take'", g["with"]["verdict"] == "take", g["with"]["label"])
check("patterns: a group clearly losing is 'avoid'", g["against"]["verdict"] == "avoid", g["against"]["label"])
check("patterns: under 30 trades -> too few to tell", g["unclear"]["verdict"] == "few")
check("patterns: real trades and would-have trades are counted separately", g["with"]["real"] + g["with"]["shadow"] == 80 and g["with"]["shadow"] > 0)
check("patterns: summary lists what to take and what to avoid", rep["take"][0]["group"] == "with" and rep["avoid"][0]["group"] == "against")
lucky = [dict(f={"trend": "with"}, r=(1.5 if j < 60 else -0.2), t=T0 + j * H, shadow=False) for j in range(120)]
gl = J.pattern_report(lucky)["features"][0]["groups"][0]
check("patterns: a result that only held in one spell of time is NOT trusted", gl["verdict"] == "unclear" and "both halves" in gl["label"], gl["label"])
noise = [dict(f={"trend": "with"}, r=(1.0 if j % 2 else -1.0), t=T0 + j * H, shadow=False) for j in range(200)]
check("patterns: a coin-flip group stays 'can't tell'", J.pattern_report(noise)["features"][0]["groups"][0]["verdict"] == "unclear")
check("patterns: buckets in a sensible order", [x["name"] for x in next(f for f in J.pattern_report([dict(f={"rsi5_against": v}, r=0, t=T0, shadow=False)
      for v in (80, 10, 50)])["features"] if f["key"] == "rsi5_against")["groups"]] == ["under 30", "45-55", "70+"])
check("patterns: empty is fine", J.pattern_report([])["n"] == 0)

closed = [dict(coin="BTC", setup="REVERSAL", side="long", entry_time=T0, signal_time=T0, exit_time=T0 + H, r=1.0, pnl=100.0,
               features={"trend": "with"}), dict(coin="ETH", setup="REVERSAL", side="long", entry_time=T0, exit_time=T0 + H, r=-1.0, pnl=-100.0)]
shadows = [dict(coin="BTC", setup="REVERSAL", side="long", time=T0 + 5, r=-1.0, features={"trend": "against"}, skip_kind="max_open"),
           dict(coin="SOL", setup="REVERSAL", side="long", time=T0 + 9, r=None, result="no data")]
pr = J.pattern_rows(closed, shadows)
check("patterns: uses real trades that have a snapshot + finished shadow trades (older trades without one are left out)",
      len(pr) == 2 and [z["shadow"] for z in pr] == [False, True])
check("patterns: coin filter", len(J.pattern_rows(closed, shadows, "ETH")) == 0 and len(J.pattern_rows(closed, shadows, "BTC")) == 2)
bot = dict(key="bz", name="Z", start=10_000, equity=10_000, closed=[dict(x, qty=1, entry=1, stop=1, target=1, why="target", fees=0) for x in closed],
           open=[], cfg=cfg, shadows=shadows, shadows_open=[dict(coin="BTC")])
d = J.dashboard([bot])["bots"][0]
check("dashboard: each bot carries its Patterns reports (taken and skipped kept apart) and how many setups are still being followed",
      d["patterns_taken"]["n"] + d["patterns_skipped"]["n"] == 2 and d["patterns_skipped"]["real"] == 0 and d["patterns_taken"]["shadow"] == 0 and d["shadows_open"] == 1)
check("dashboard: the snapshot numbers aren't sent with every trade row (keeps the page light)", all("features" not in x for x in d["trades"]))
t = time.time(); big = [dict(rows[j % len(rows)], t=T0 + j) for j in range(20_000)]
J.pattern_report(big); ms = (time.time() - t) * 1000
check("patterns: 20,000 outcomes are worked out quickly", ms < 3000, f"{ms:.0f} ms")

# ---------- wired into the bots, without changing how they trade ----------
src = open(_setup.ROOT / "terminal.py").read()
check("terminal: every new trade carries its snapshot", 'pos["features"] = feats' in src)
check("terminal: skipped setups AND setups a copy's extra rule turned down are followed",
      src.count("self.memory.add(") == 4 and '"blocked", self.features_of(' in src and "entry[\"skip\"], journal.skip_kind(" in src)
check("terminal: shadow trades are moved forward in the bot's loop", "self.memory.step(self.candles_1m, now)" in src)
check("terminal: the snapshot is taken after the decision, from the same candle (no effect on it)",
      src.index("for sig in ctx.evaluate(i):") < src.index("feats = self.features_of(ctx, i, sig, d)") < src.index("self.book.can_open(sig, coin)"))
tm_src = open(_setup.ROOT / "trade_memory.py").read()
check("trade_memory sends no requests and places no trades", not any(w in tm_src for w in ("requests", "urllib", "ccxt", "Book(", ".enter(")))

# end to end: a bot finds a setup while its account is full -> followed as a shadow trade; then it takes one -> snapshot on it
T.HERE = tmp
class FakeRules:
    class Context(V.Context):
        def evaluate(self, i):
            c = float(self.c[i])
            return [S.Signal("VWAP", "long", int(self.t5[i]) + M5, c, c * 0.99, c * 1.02, {"why": "test"})]
b = T.PaperBot("bt", "Test", FakeRules, dict(V.CONFIG, max_open=1), ("VWAP",), "e2e_account.json", needs_futures=False)
now = int(time.time() * 1000)
last = (now // M5) * M5 - M5
live = _setup.practice_candles(days=3)
live["timestamp"] = live["timestamp"] - int(live["timestamp"].iloc[-1]) + last
T.COIN["BTC"]["candles"].update({"5m": live, "15m": live, "1h": live, "4h": live, "1m": None})
T.COIN["BTC"]["loading"], T.COIN["BTC"]["fresh_at"] = None, now + 10_000
for cn in T.C.ORDER:
    if cn != "BTC":
        b.per[cn]["last_eval"] = 1 << 60                   # only BTC in this test
b.book.open.append(dict(coin="ETH", setup="VWAP", side="long", entry=1.0, stop=0.9, target=1.2, qty=1.0, fees=0.0,
                        risk_usd=1.0, entry_time=now))   # account full (max 1)
price = float(live["close"].iloc[-1])
T.PaperBot._px["BTC"] = (time.time() + 60, price)
with b.lock:
    b.step_coin("BTC", now, price)
check("end to end: a setup skipped because the account was full is followed as a shadow trade",
      len(b.memory.open) == 1 and b.memory.open[0]["skip_kind"] == "max_open" and b.memory.open[0]["features"].get("rsi5_against") is not None,
      b.memory.open[:1])
b.book.open.clear(); b.per["BTC"]["last_eval"] = 0; b.book.last_exit = {}
with b.lock:
    b.step_coin("BTC", now, price)
check("end to end: a trade it takes carries the setup's numbers", len(b.book.open) == 1 and b.book.open[0].get("features", {}).get("rr") is not None,
      b.book.open[:1])
jd = T.journal_data
T.BOTS.clear(); T.BOTS["bt"] = b
d = T.journal_data()
check("end to end: the dashboard shows the bot's Patterns and the setup being followed", d["bots"][0]["shadows_open"] == 1 and "patterns_skipped" in d["bots"][0])
page = J.JOURNAL_PAGE
check("page: has the Patterns tab, explained in plain words", "'Patterns'" in page and "setups it did not take</b>" in page and "real trades</b>" in page and "patternsView" in page)
print(f"\n{sum(R)}/{len(R)} passed")
