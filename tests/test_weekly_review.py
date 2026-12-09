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

# the terminal's side: a separate low-priority process, and the /weekly page
import subprocess, sys, terminal as T
r = subprocess.run([sys.executable, str(_setup.ROOT / "weekly_review.py"), "--root", str(root), "--week-end", "2026-12-14", "--quiet"],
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
