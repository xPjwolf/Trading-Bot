"""The weekly brain review (weekly_review.py): replays the week's setups through the start-of-week and end-of-week
brain, fairly (never judging a day whose answers it learned from), lists what supported / went against each setup,
writes its report, never touches the bots' own files, and only runs once a week."""
import json, os, tempfile, time; from pathlib import Path; from datetime import datetime, timedelta; import _setup
import numpy as np
import weekly_review as W, strategy as S, project as P
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H = 3_600_000
cfg = P.CONFIG
w0, w1 = W.week_bounds("2026-12-14")
check("week: the 7 days ending on the given Monday 00:00", w1 - w0 == 7 * 24 * H and datetime.fromtimestamp(w1 / 1000).weekday() == 0)

rng = np.random.default_rng(3)
def out(t, result, trend, kind="max_open"):
    r = {"target": S.net_rr(100, 99, 102, cfg), "stop": -1.0, "time": 0.1}[result]
    k = int(t // H)
    f = dict(trend=trend, rsi5_against=30 + k % 7, delta_strength=1.0 + (k % 3) * 0.1, rr=1.68, hour_utc=k % 24)
    return dict(coin="BTC", setup="REVERSAL", side="long", time=int(t), start=int(t), entry=100.0, stop=99.0, target=102.0,
                result=result, r=r, exit_time=int(t + 2 * H), features=f, skip_kind=kind,
                best=2.0 if result == "target" else 0.3, worst=1.0 if result == "stop" else 0.3)

# before the week: both trends roughly break-even, so the start-of-week brain takes everything
pre = [out(w0 - (200 - i) * 2 * H, "target" if rng.random() < 0.4 else "stop", "with" if i % 2 else "against") for i in range(200)]
# the week: setups against the trend keep losing, with the trend keep winning -> by the end it should skip "against"
week = [out(w0 + i * H + 1, ("stop" if rng.random() < 0.9 else "target") if i % 2 == 0 else ("target" if rng.random() < 0.7 else "stop"),
            "against" if i % 2 == 0 else "with", kind="taken" if i % 3 == 0 else "max_open") for i in range(160)]

root = Path(tempfile.mkdtemp())
paper = root / "data" / "paper"; paper.mkdir(parents=True)
def write(fname, rows):
    (paper / fname.replace(".json", "_shadows.jsonl")).write_text("".join(json.dumps(x) + "\n" for x in rows) + '{"half-writ', encoding="utf-8")
for k, name, fname, _, _ in W.bot_list():
    if k in ("b4", "b8"):
        write(fname, pre + week)
write("project_account.json", pre + week)               # Project's memory: the Learned Filter reads it too
before = {p.name: p.stat().st_mtime_ns for p in paper.iterdir()}

t = time.time()
rep = W.run(root, "2026-12-14", say=lambda *_: None, pause=0)
took = time.time() - t
by = {b["key"]: b for b in rep["bots"]}
b4 = by["b4"]
check("runs for every brain bot (not Project, the control group)", set(by) == {k for k, *_ in W.bot_list()} and "b3" not in by, sorted(by))
check("a bot with no memory files is reported plainly, no crash", by["b2"]["setups"] == 0 and "no finished setups" in by["b2"]["verdict"])
check("counts the week's setups, taken or not (a half-written last line is skipped)", b4["setups"] == 160 and b4["taken_live"] == 54, (b4["setups"], b4["taken_live"]))
a = b4["arms"]
check("start-of-week brain: knew nothing clear yet, took every setup", a["start"]["taken"] == 160 and a["rules"]["taken"] == 160, a["start"])
check("end-of-week brain (fair) learned to skip the losing kind", a["end_fair"]["skipped"] >= 50 and a["end_fair"]["total_r"] > a["start"]["total_r"],
      (a["end_fair"]["skipped"], round(a["end_fair"]["total_r"], 1), round(a["start"]["total_r"], 1)))
check("verdict: smarter, beyond luck, with the gain in R", b4["verdict"] == "smarter, beyond luck" and b4["improvement"]["total"] > 0
      and b4["improvement"]["lo"] > 0, (b4["verdict"], round(b4["improvement"]["total"], 1)))
check("what it learned this week is listed", any("against loses" in x for x in b4["learned"]), b4["learned"][:4])
src = W.load_sources(paper, W.bot_list())["b4"]
fb = W.make_brain("brain", cfg, src["own"], src["others"], w1, drop=(w0, w0 + 24 * H))
check("the fair brain never judges a day it learned from: each day's brain leaves that day's setups out",
      len(fb.rows) > 0 and not any(w0 <= int(x["time"]) < w0 + 24 * H for x in fb.rows), len(fb.rows))
fb8 = W.make_brain("learned", cfg, src["own"], [src["own"]], w1, drop=(w0, w1))
check("...for the Learned Filter too (its other bots' memories are filtered the same way)",
      not any(w0 <= int(x["time"]) < w1 for x in fb8.rows))
fresh = W.make_brain("brain", cfg, src["own"], src["others"], w0 + 3 * 24 * H)
borrowed = W.make_brain("brain", cfg, src["own"], src["others"], w0 + 3 * 24 * H, reuse=W.make_brain("brain", cfg, src["own"], src["others"], w1))
qs = [x for x in src["own"] if int(x["time"]) >= w0 + 3 * 24 * H][:60]
check("a brain that borrows another's worked-out numbers decides exactly like one built from scratch",
      [W.decide(fresh, x, w0 + 3 * 24 * H) for x in qs] == [W.decide(borrowed, x, w0 + 3 * 24 * H) for x in qs] and len(qs) == 60)
live = W.tbrain.Brain(W.Frozen(src["own"] + src["others"][0]), cfg)
check("...and exactly like the live brain asked at the same moment", [W.decide(fresh, x, w0 + 3 * 24 * H) for x in qs] == [W.decide(live, x, w0 + 3 * 24 * H) for x in qs])
x0 = next(x for x in b4["list"] if x["start"] != x["end"])
check("each setup lists what supported it and what went against it (with each group's record)",
      any("Higher-timeframe trend: against" in i["what"] for i in x0["against"]) and all("avg_r" in i and "n" in i for i in x0["against"] + x0["supporting"]),
      (x0["supporting"][:2], x0["against"][:2]))
check("the Learned Filter (b8) is replayed with its own brain too", by["b8"]["setups"] == 160 and "arms" in by["b8"], by["b8"]["verdict"])
d = root / "data" / "weekly_review"
page = (d / "2026-12-14.html").read_text(encoding="utf-8")
check("writes the report (.json + page + latest.json)", (d / "2026-12-14.json").exists() and json.loads((d / "latest.json").read_text())["file"] == "2026-12-14.html")
check("the page explains the test and shows every bot", "Weekly brain review" in page and "Smart Exits" in page and "changed its mind" in page)
after = {p.name: p.stat().st_mtime_ns for p in paper.iterdir()}
check("never writes to the bots' own files (memory, diaries, accounts)", before == after, set(after) ^ set(before))
check("quick enough to run weekly in the background", took < 60, f"{took:.1f}s")

# peeking vs fair: the peeking brain has seen every answer, so it can only look as good or better
check("peeking brain shown only for comparison, never the verdict", "end_peek" in a and b4["improvement"]["n"] == 160)

# a different week with nothing in it
rep2 = W.run(root, "2027-03-01", say=lambda *_: None, pause=0)
check("an empty week: every bot says so, no crash", all(b["setups"] == 0 for b in rep2["bots"]))

# a broken memory file never stops the others
(paper / "project_breakeven_account_shadows.jsonl").write_text("not json\n" * 5, encoding="utf-8")
rep3 = W.run(root, "2026-12-14", say=lambda *_: None, pause=0)
check("a damaged file doesn't stop the review", {b["key"]: b for b in rep3["bots"]}["b4"]["verdict"] == "smarter, beyond luck")

# when it runs: Monday 00:30 onwards, once per week
mon = datetime(2026, 12, 14, 0, 10)
check("due: not before Monday 00:30", not W.due(root, mon))
check("due: never before the first scheduled week (Monday Dec 14 2026), even if the terminal restarts today",
      not W.due(Path(tempfile.mkdtemp()), datetime(2026, 12, 9, 12, 0)) and not W.due(Path(tempfile.mkdtemp()), datetime(2026, 12, 13, 23, 59))
      and W.due(Path(tempfile.mkdtemp()), datetime(2026, 12, 14, 0, 31)))
check("due: already written for that week -> not again", not W.due(root, mon + timedelta(hours=1)))
check("due: a week with no report yet -> runs (also catches up if the PC was off Monday)", W.due(root, datetime(2026, 12, 23, 9, 0)))

# ---------- exits: replayed minute by minute on saved 1m candles ----------
import pandas as pd, trade_memory as M, trade_brain as TB, coins as C, fetch_candles as FC
root2 = Path(tempfile.mkdtemp()); paper2 = root2 / "data" / "paper"; paper2.mkdir(parents=True)
M1 = 60_000
t_first, t_last = w0 - 40 * 24 * H, w1 + 24 * H
ts = np.arange(t_first, t_last, M1, dtype=np.int64)
px = np.full(len(ts), 100.0)
def shape(t0, peak):
    """from t0: 50 minutes up to `peak`, then 60 minutes down to 98.5 (through the stop at 99) - unless the target came first"""
    a = int((t0 - t_first) // M1)
    px[a:a + 50] = np.linspace(100.0, peak, 50)
    px[a + 50:a + 110] = np.linspace(peak, 98.5, 60)
setups = []                                              # (start, peak, trend, setup, rsi)
for i in range(400):                                     # before the week: never got far (+0.3R), then the stop
    setups.append((w0 - 35 * 24 * H + i * 2 * H, 100.3, "against" if i % 2 else "with", "REVERSAL" if i % 2 else "CONTINUATION", 60))
for i in range(80):                                      # the week: reversals against the trend reach +1R then give it all back;
    win = i % 4 == 0                                     # continuations with the trend go on to the target
    setups.append((w0 + i * 2 * H + 10 * M1, 102.5 if win else 101.0, "with" if win else "against",
                   "CONTINUATION" if win else "REVERSAL", 40))
for t0, peak, *_ in setups:
    shape(t0, peak)
df = pd.DataFrame(dict(timestamp=ts, open=px, high=px, low=px, close=px, volume=1.0))
df.to_parquet(root2 / "data" / FC.file_for("coinbase", C.COINS["BTC"]["symbol"], "1m").name)
rows = []
for k, (t0, peak, trend, kind_, rsi) in enumerate(setups):
    sh = dict(coin="BTC", setup=kind_, side="long", time=int(t0), start=int(t0), entry=100.0, stop=99.0, target=102.0,
              skip_kind="taken" if k % 2 else "max_open", features=dict(trend=trend, rsi5_against=rsi, rr=1.68, delta_strength=1.0, volume_ratio=1.0, volatility=1.0, hour_utc=int(t0 // H) % 24))
    M.follow(sh, df, cfg, t_last)
    rows.append(sh)
(paper2 / "project_smart_exits_account_shadows.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
c = W.load_candles(root2)
wk = [x for x in rows if x["time"] >= w0]
check("exits: candles read from the saved 1m file; each setup's 5m closes from +0.5R until it ended",
      "BTC" in c and W.exit_points(wk[0], c) and all(t % (5 * M1) == 0 and t < wk[0]["exit_time"] for t, _ in W.exit_points(wk[0], c))
      and all((p - 100.0) >= TB.EXIT_MIN_R for _, p in W.exit_points(wk[0], c)), W.exit_points(wk[0], c)[:3])
check("exits: no candles for a coin -> that setup isn't replayed (kept at its plain outcome, and counted)",
      W.exit_points(dict(wk[0], coin="ZEC"), c) is None)
src2 = W.load_sources(paper2, W.bot_list())["b4"]
eb = W.make_brain("brain", cfg, src2["own"], src2["others"], w1, drop=(w0, w0 + 24 * H))
same, n_pts = True, 0
for x in wk:
    pos = dict(coin="BTC", setup=x["setup"], side=x["side"], entry=x["entry"], stop=x["stop"], orig_stop=x["stop"],
               target=x["target"], features=x["features"])
    first = next(((t, p_) for t, p_ in W.exit_points(x, c) if eb.exit_check(pos, p_, w1)), None)
    n_pts += len(W.exit_points(x, c))
    mine = W.exit_with(eb, x, W.exit_points(x, c), cfg, w1)
    same &= (mine[1] == (first is not None)) and (first is None or abs(mine[0] - M.r_at(x, first[1], cfg)) < 1e-12)
check("exits: the replay asks exactly the live question (same answers as Brain.exit_check at every 5m close)", same and n_pts > 300, n_pts)
r2 = W.run(root2, "2026-12-14", say=lambda *_: None, pause=0)
e4 = {b["key"]: b for b in r2["bots"]}["b4"]
ex = e4["exits"]
check("exits: start-of-week brain had never seen a +1R give-back, so it held everything", ex["arms"]["start"]["banked"] == 0, ex["arms"]["start"])
check("exits: end-of-week brain (fair) learned to bank the give-backs", ex["arms"]["end_fair"]["banked"] >= 20
      and ex["arms"]["end_fair"]["total_r"] > ex["arms"]["start"]["total_r"], ex["arms"]["end_fair"])
check("exits: verdict smarter beyond luck, gain in R", e4["exit_verdict"] == "smarter, beyond luck" and ex["improvement"]["total"] > 10,
      (e4["exit_verdict"], round(ex["improvement"]["total"], 1)))
banked = [x for x in e4["list"] if x["exit_end"] is not None]
check("exits: a banked setup closes at the 5m close after costs (the same maths as a real trade)",
      banked and all(0.3 < x["exit_end"] < 1.0 and x["result"] == "stop" for x in banked[:10]), [x["exit_end"] for x in banked[:3]])
check("exits: winners that went on to the target aren't cut short", all(x["exit_end"] is None for x in e4["list"] if x["result"] == "target"))
check("exits: entries and exits together: a skipped setup counts 0, a taken one its exit-replayed R",
      e4["arms"]["end_fair"]["taken"] == 0 and e4["both"]["totals"]["end_fair"] == 0.0 and abs(e4["both"]["rules_plain"] - sum(x["r"] for x in e4["list"])) < 0.05,
      e4["both"])
pg2 = (root2 / "data" / "weekly_review" / "2026-12-14.html").read_text(encoding="utf-8")
check("the page shows the exit test", "Exits:" in pg2 and "banked" in pg2 and "Whose exits" in pg2)

# the terminal's side: a separate low-priority process, and the /weekly page
import subprocess, sys, terminal as T
r = subprocess.run(__import__("_isolation").python_child_argv(_setup.ROOT / "weekly_review.py", "--root", str(root), "--week-end", "2026-12-14", "--quiet"),
                   capture_output=True, text=True, timeout=300)
check("runs as its own process, exactly as the terminal starts it (no output with --quiet)", r.returncode == 0 and not r.stdout.strip(), r.stderr[-300:])
T.HERE = root
check("/weekly shows the newest review", "Weekly brain review" in T.weekly_page() and "Smart Exits" in T.weekly_page())
T.HERE = Path(tempfile.mkdtemp())
check("/weekly before the first review: says when it comes", "No review yet" in T.weekly_page())
calls, sleeps = [], []
class Stop(Exception): pass
def fake_sleep(s):
    sleeps.append(s)
    if len(sleeps) > 2: raise Stop
def fake_run(cmd, **kw):
    calls.append((cmd, kw)); return subprocess.CompletedProcess(cmd, 0, "", "")
real_sleep, real_run, real_due = T.time.sleep, subprocess.run, W.due
T.time.sleep, subprocess.run, W.due = fake_sleep, fake_run, (lambda root=None, now=None: True)
try:
    T.weekly_review_worker()
except Stop:
    pass
finally:
    T.time.sleep, subprocess.run, W.due = real_sleep, real_run, real_due
check("worker: waits 10 minutes after a start, then runs the review when it's due, in the background",
      sleeps[0] == 600 and calls and calls[0][0][-1] == "--quiet" and calls[0][0][1].endswith("weekly_review.py") and T.WEEKLY["last"]["ok"],
      (sleeps, calls[:1]))
print(f"\n{sum(R)}/{len(R)} passed"); raise SystemExit(0 if all(R) else 1)
