"""Fixes from the outside (Gemini) code review, Dec 2026. Each check below failed on the code before the fix.

  1. Floors/Ceilings: a reaction it throws away (not at a 4h/daily level) no longer blocks a real one nearby for an hour.
  2. Trendlines: a bounce is measured against where the line was when the extreme happened, not where it is now.
  3. The futures-delta line in the checklist names the chart's coin (it said "BTC" on ETH/SOL/ZEC too).
  4. Project and its copies share one set of candles + indicators per coin and candle - with identical decisions.
  5. Order-book hour files are saved outside the terminal's lock; Ctrl+C isn't held up by an open page.
  6. After the PC sleeps, open trades replay the missed minutes (a stop hit while asleep closes at the stop);
     no RuntimeWarning when both RSI values are missing; page: copy-bot overlays show while their tab is open,
     forming-candle futures volume doesn't flicker.
"""
import copy, tempfile, time, warnings
from pathlib import Path
import _setup
import numpy as np, pandas as pd
import backtest as B
import project as P
import project_clones as X
import strategy as S
import record_orderbook as rob

R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

M5, H = 300_000, 3_600_000
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
rng = np.random.default_rng(5)
delta = {int(t): float(rng.normal(0, 30)) for t in c5.timestamp}

class Gate:
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None): return (t // M5) % 3 == 0, {"mode": "normal", "15m_rsi": "stub"}

GATE = Gate()
def fresh(Ctx, cfg, coin="BTC"):
    return Ctx(c5, c15, c1h, c4h, delta=delta, timing=GATE, armed={}, cfg=cfg, coin=coin)

# ---------- 1. Floors/Ceilings re-arm ----------
fc = fresh(X.FLOOR.Context, X.FLOOR.CONFIG)
j = len(fc.t5) - 200
near = fc.cfg["level_near_atr"] * fc.atr15_at(int(fc.t5[j]) + M5)
L = float(fc.c[j - 1]) + 3 * near                         # a level just above the market
fc.h, fc.c, fc.l = fc.h.copy(), fc.c.copy(), fc.l.copy()
for k in (j, j + 3):                                      # two candles poke up into it and close back under
    fc.h[k], fc.c[k], fc.l[k] = L, L - 0.2 * near, min(fc.l[k], L - near)
fc.zones, fc._zone_t = [], np.array([], dtype=np.int64)   # keep it to this one level
fc.levels_at = lambda jj: ([(L, "15m swing high")], [])
fc.floors_ceilings = lambda t: []                         # first poke: no 4h/daily level there -> thrown away
fc._arm(j)
check("Floors: a reaction that isn't at a 4h/daily level makes no watch", not fc.mem["watches"], fc.mem["watches"])
check("Floors: ...and isn't remembered as 'recently armed'", not any(abs(r_ - L) < 1e-9 for _, r_, _ in fc.mem["recent"]),
      fc.mem["recent"])
fc.floors_ceilings = lambda t: [dict(price=L, touches=2, tfs="4h")]     # 15 min later: it IS a 4h ceiling
fc._arm(j + 3)
w = [x for x in fc.mem["watches"] if x["kind"] == "REVERSAL"]
check("Floors: a real 4h ceiling reaction 15 min later is armed (was blocked for an hour)",
      len(w) == 1 and w[0]["side"] == "short" and "ceiling" in w[0].get("htf", ""), w)

# ---------- 2. Trendlines: bounce measured when the extreme happened ----------
tc = fresh(X.TREND.Context, X.TREND.CONFIG)
i = len(tc.t5) - 50
t_now = int(tc.t5[i]) + M5
A = 100.0
tc.atr1h_at = lambda t: A                                 # near = 0.5 x 100 = 50
slope = 20 * A / (2 * H)                                  # a steep rising support: +2000 over 2 hours
t1 = t_now - 6 * H
line = dict(tf="1h", kind="support", t1=t1, p1=1000.0, slope=slope, broken_t=None, touches=3)
val = lambda tt: line["p1"] + slope * (tt - t1)
tc.trendlines = lambda t: ([dict(line, t2=int(t), p2=val(t))], {"1h": None})
ext_t = int(tc.t5[i - 24])
tc.o, tc.h, tc.l, tc.c = tc.o.copy(), tc.h.copy(), tc.l.copy(), tc.c.copy()                                # the low printed 2 hours ago, right on the line back then
tc.l[i], tc.h[i], tc.o[i], tc.c[i] = val(t_now) + 10, val(t_now) + 60, val(t_now) + 20, val(t_now) + 50
wch = dict(id=1, kind="REVERSAL", side="long", origin="test low", ref=val(ext_t) + 5, zone=None, armed_t=ext_t + M5,
           until=t_now + H, extreme=val(ext_t), extreme_t=ext_t, invalid=val(ext_t) - 100)
checks, ready, sig = tc._judge(i, wch)
tl = next(x for x in checks if x["name"].startswith("1h/4h trendline"))
check("Trendlines: a low that touched a rising line 2h ago counts as a bounce off it", tl["ok"] is True, tl["detail"])
wch2 = dict(wch, extreme=val(ext_t) - 400)                # 400 under the line back then: not a bounce
tl2 = next(x for x in tc._judge(i, wch2)[0] if x["name"].startswith("1h/4h trendline"))
check("Trendlines: a low far from where the line was is not a bounce", tl2["ok"] is not True, tl2["detail"])
pc = fresh(P.Context, P.CONFIG)
ws = []
for k in range(len(pc.t5) - 600, len(pc.t5) - 1):
    pc.evaluate(k)
    ws += [dict(x) for x in pc.mem["watches"]]
check("Project's watches record when their extreme / correction happened",
      all(("extreme_t" in x) if x["kind"] == "REVERSAL" else ("corr_t" in x) for x in ws) and ws, len(ws))
okt = all(int(pc.t5[0]) <= x["extreme_t"] < x["until"] and abs((pc.l if x["side"] == "long" else pc.h)[
          int(np.searchsorted(pc.t5, x["extreme_t"]))] - x["extreme"]) < 1e-9 for x in ws if x["kind"] == "REVERSAL")
check("...and that candle really printed the extreme", okt)

# ---------- 3. delta unit ----------
sol = fresh(P.Context, P.CONFIG, coin="SOL")
dets = []
for k in range(len(sol.t5) - 400, len(sol.t5) - 1):
    sol.evaluate(k)
    dets += [ch["detail"] for cd in sol.cards for ch in cd["checks"] if ch["name"].startswith("Futures delta") and ch["detail"] != "no data"
             and ch["ok"] is not None]
check("Delta line names the coin (SOL), never 'BTC'", dets and all(d.endswith(" SOL") for d in dets), dets[:2])
base_ctx = S.Context(c5, c15, c1h, c4h, delta=delta, use_walls=False, use_funding=False, coin="ETH")
dd = [ch["detail"] for k in range(len(c5) - 300, len(c5) - 1) for cd in base_ctx.diagnose(k) for ch in cd["checks"]
      if "elta" in ch["name"] and ch["detail"] and ch["detail"][0] in "+-"]
check("Shared engine's delta lines name the coin too (ETH)", dd and all(" ETH" in d and "BTC" not in d for d in dd), dd[:2])

# ---------- 4. shared indicators, same decisions ----------
lo, hi = len(c5) - 700, len(c5) - 1
def run_fresh(r):
    cx = fresh(r.Context, r.CONFIG)
    out = []
    for k in range(lo, hi):
        sigs = cx.evaluate(k)
        out.append(([(s.setup, s.side, round(s.entry, 6), round(s.stop, 6), round(s.target, 6)) for s in sigs],
                    [(c["setup"], c["side"], c["ready"], [(x["name"], x["ok"], x["detail"]) for x in c["checks"]]) for c in cx.diagnose(k)]))
    return out
rules = [("b3", P)] + [(k, r) for k, r, _, _, _ in X.CLONES]
want = {k: run_fresh(r) for k, r in rules}
mems = {k: {} for k, _ in rules}
got = {k: [] for k, _ in rules}
t = time.time()
for k_ in range(lo, hi):                                  # live-like: one shared build per candle, five bots on top
    shared = P.Context(c5, c15, c1h, c4h, delta=delta, timing=GATE, armed={}, cfg=P.CONFIG)
    for k, r in rules:
        cx = r.Context.from_shared(shared, cfg=r.CONFIG, armed=mems[k])
        sigs = cx.evaluate(k_)
        got[k].append(([(s.setup, s.side, round(s.entry, 6), round(s.stop, 6), round(s.target, 6)) for s in sigs],
                       [(c["setup"], c["side"], c["ready"], [(x["name"], x["ok"], x["detail"]) for x in c["checks"]]) for c in cx.diagnose(k_)]))
    if k_ - lo >= 40:
        break
for k, r in rules:
    n = len(got[k])
    check(f"Shared indicators: {r.NAME if hasattr(r, 'NAME') else 'Project'} - same entries + checklist as building its own "
          f"({n} candles)", got[k] == want[k][:n], next(((i_, got[k][i_], want[k][i_]) for i_ in range(n) if got[k][i_] != want[k][i_]), ""))
# one shared base for the whole run (the arrays never change), five memories on top: full 700 candles
shared = P.Context(c5, c15, c1h, c4h, delta=delta, timing=GATE, armed={}, cfg=P.CONFIG)
def same(a, b):
    if isinstance(a, np.ndarray): return isinstance(b, np.ndarray) and a.shape == b.shape and bool(np.all((a == b) | (a != a)))
    if isinstance(a, pd.DataFrame): return a.equals(b)
    if isinstance(a, dict): return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)): return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return a == b or (a != a and b != b)
snap = {a: copy.deepcopy(v) for a, v in shared.__dict__.items() if a not in ("_memo", "mem", "timing", "cards", "_cards_i")}
mems = {k: {} for k, _ in rules}
ctxs = {k: r.Context.from_shared(shared, cfg=r.CONFIG, armed=mems[k]) for k, r in rules}
got = {k: [] for k, _ in rules}
for k_ in range(lo, hi):
    for k, r in rules:
        cx = ctxs[k]
        sigs = cx.evaluate(k_)
        got[k].append(([(s.setup, s.side, round(s.entry, 6), round(s.stop, 6), round(s.target, 6)) for s in sigs],
                       [(c["setup"], c["side"], c["ready"], [(x["name"], x["ok"], x["detail"]) for x in c["checks"]]) for c in cx.diagnose(k_)]))
nsig = {k: sum(len(g[0]) for g in got[k]) for k in got}
check("Shared indicators: all the Project bots, interleaved, 700 candles - identical to each building its own",
      all(got[k] == want[k] for k in got), nsig)
check("Shared indicators: the bots really trade in this run (so the comparison means something)", sum(nsig.values()) > 0, nsig)
check("Shared indicators: no bot changed the shared candles/indicators",
      all(same(shared.__dict__[a], v) for a, v in snap.items()), [a for a, v in snap.items() if not same(shared.__dict__[a], v)])
check("Shared indicators: each bot keeps its own watches", len({id(ctxs[k].mem) for k in ctxs}) == len(ctxs) and ctxs["b3"].mem is mems["b3"])
tt = time.time(); [fresh(r.Context, r.CONFIG) for _, r in rules]; t_own = time.time() - tt
tt = time.time(); sh = P.Context(c5, c15, c1h, c4h, delta=delta, timing=GATE, armed={}, cfg=P.CONFIG)
[r.Context.from_shared(sh, cfg=r.CONFIG, armed={}) for _, r in rules]; t_sh = time.time() - tt
check("Shared indicators: setting up all the Project bots for a candle is at least 2x faster", t_sh * 2 < t_own,
      f"{t_own:.2f}s each-their-own vs {t_sh:.2f}s shared")

# terminal uses it (and still hands each bot its own settings)
import terminal as T
src = open(_setup.ROOT / "terminal.py").read()
body = src[src.index("    def context(self, coin, t_eval, d):"):src.index("    def shared_context(")]
check("terminal: Project bots build from the shared candles + indicators, with their OWN settings and memory",
      "from_shared(self.shared_context(" in body and "cfg=self.cfg, armed=self.per[coin][\"armed\"]" in body)

# ---------- 5. disk I/O outside the lock, daemon threads ----------
bw = src[src.index("def book_worker"):src.index("# ---------- helpers for heatmap") if "# ---------- helpers for heatmap" in src else src.index("def parse_ex")]
lock_at = bw.index("with LOCK:\n                        if new_hour")
check("order books: the new hour's file is opened/saved BEFORE taking the lock", bw.index("store.roll_load(ts)") < lock_at)
check("order books: inside the lock only memory is touched", "store.install(*new_hour)" in bw[lock_at:lock_at + 300])
check("web server: Ctrl+C isn't held up by an open page (daemon threads)", "server.daemon_threads = True" in src)
tmp = Path(tempfile.mkdtemp(prefix="rob_"))
st = rob.HourlyStore(tmp / "x")
h0 = 1_797_000_000_000 - 1_797_000_000_000 % H
st.add(h0 + 1000, 100.0, [("bid", 99.0, 1.0)])
st.add(h0 + 2000, 100.0, [("ask", 101.0, 2.0)])
check("order books: rolling to a new hour isn't needed within the hour", not st.needs_roll(h0 + H - 1))
nh = st.roll_load(h0 + H + 5)
check("order books: roll_load saves the finished hour to disk (2 rows)", len(pd.read_parquet(st.path_for(st.hour))) == 2 and nh[1] == [])
st.install(*nh); st.add(h0 + H + 5, 100.0, [("bid", 98.0, 3.0)])
check("order books: new hour starts with just its own rows", st.hour == nh[0] and len(st.rows) == 1)
st2 = rob.HourlyStore(tmp / "x")                          # restart mid-hour: resumes the saved rows
st2.add(h0 + 3000, 100.0, [("bid", 97.0, 1.0)])
check("order books: a restart mid-hour still resumes that hour's saved rows", len(st2.rows) == 3, len(st2.rows))

# ---------- 6. sleep catch-up, NaN guard, page bits ----------
T.HERE = Path(tempfile.mkdtemp(prefix="bot_"))           # never the real data folder
T.PaperBot.SHARED_CTX.clear()
now = int(time.time() * 1000)
def m1(rows):
    return pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
_n = [0]
def sleepy_bot(full_at, live):
    _n[0] += 1                                            # a fresh account file each time
    b = T.PaperBot("b3", "Project", P, P.CONFIG, P.SETUPS, f"p{_n[0]}.json", needs_futures=True, timing_cfg={})
    b.enabled = False                                     # exits only (no new trades) for this check
    b.book.open = [dict(coin="BTC", setup="REVERSAL", side="long", entry_time=now - 3 * H, entry=100.0, stop=95.0,
                        target=110.0, qty=1.0, fees=0.04, risk_usd=5.2, reasons={}, signal_time=now - 3 * H,
                        planned_rr=1.8, entry_slip=0.0)]
    m0 = (now - 20 * 60_000) // 60_000 * 60_000
    rows = [(m0 + k * 60_000, 100, 100.5, 94.0 if k == 6 else 99.5, 100, 1) for k in range(19)]   # dipped to 94 while asleep
    with T.LOCK:
        T.COIN["BTC"]["candles"] = {"1m": m1(rows)}
        T.COIN["BTC"]["books"] = {"coinbase": dict(mid=live, rows=[], ts=now)}
        T.COIN["BTC"]["primary"] = "coinbase"
        T.COIN["BTC"]["full_at"] = full_at
    T.PaperBot._px.clear()
    b._last_step = now - 25 * 60_000                      # the bots last ran 25 minutes ago (PC asleep)
    return b
b = sleepy_bot(now + 10_000, live=101.0)
b.step()
x = b.book.closed[-1] if b.book.closed else None
check("Sleep: a stop hit while the PC slept closes at the stop when it wakes (price is back at 101)",
      x is not None and x["why"] == "stop" and abs(x["exit"] - 95.0) < 0.1, x and (x["why"], x["exit"]))
check("Sleep: ...with the time of the candle that hit it, not the wake-up time", x is not None and x["exit_time"] < now - 5 * 60_000,
      x and (now - x["exit_time"]) // 60_000)
check("Sleep: the activity log says it checked the missed candles", any("checking the missed candles" in e["text"] and "asleep or busy" in e["text"] for e in b.events))
b = sleepy_bot(now - 30 * 60_000, live=90.0)              # candles for the gap aren't in yet, live price is under the stop
b.step()
check("Sleep: waits for the missed candles before closing at a live price", not b.book.closed and b.gap is not None)
with T.LOCK:
    T.COIN["BTC"]["full_at"] = int(time.time() * 1000) + 5000
T.PaperBot._px.clear(); b.step()
x = b.book.closed[-1] if b.book.closed else None
check("Sleep: ...then replays them: stopped at 95 (not 90)", x is not None and abs(x["exit"] - 95.0) < 0.1, x and x["exit"])
b = sleepy_bot(now + 10_000, live=101.0); b._last_step = now - 2000           # a normal 2s step: no replay
b.step()
check("Sleep: no gap -> nothing replayed (the 94 dip from earlier isn't re-checked)", not b.book.closed and b.gap is None)
with warnings.catch_warnings():
    warnings.simplefilter("error")
    try:
        v = S._rsi_max(np.nan, np.nan); w_ = S._rsi_min(np.float64("nan"), 40.0); ok = np.isnan(v) and w_ == 40.0
    except RuntimeWarning:
        ok = False
check("RSI: both values missing -> NaN without a RuntimeWarning; one missing -> the other", ok)
page = T.PAGE
check("Page: a copy bot's lines/levels show while its tab is open", "panelOn(pid) || botTab === k" in page)
check("Page: forming candles' futures volume never shrinks between refreshes (no flicker)",
      "n[0] < o[0]" in page and "futVKey === key" in page)

print(f"\n{sum(R)}/{len(R)} passed")
