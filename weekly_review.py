"""
weekly_review.py - once a week: how much smarter did each bot's brain get?

THE QUESTION
  A brain learns all week, so by Sunday it knows more than it did on Monday - but it traded the week with whatever it
  knew at each moment. This replays the week's setups (every setup the bot found, taken or not) through:
    1. Rules only          - take every setup (what the bot's rules alone would have done)
    2. Start-of-week brain - what it knew last Monday 00:00
    3. During the week     - what it knew at the start of each day (close to how it really traded)
    4. End-of-week brain   - what it knows now, judging the same setups. FAIR version: for each day, the brain is
                             rebuilt without that day's setups, so it never judges a setup whose answer it learned
                             from ("leave one day out"). The peeking version is shown too, only for comparison.
  Score: a taken setup earns its plain outcome in R (after costs), a skipped one earns 0. "Got smarter" = the fair
  end-of-week brain beats the start-of-week brain on the same setups, clearly beyond luck (99% range above 0).

  EXITS: every setup is also played minute by minute on the saved 1m candles (data/coinbase_<coin>_1m.parquet), as if
  taken, and on each 5m close it was still open each brain is asked the live question (Brain.exit_check: bank the profit
  now?). Banked = closed at that close after costs; otherwise its plain outcome. Same arms, same fair leave-one-day-out
  rule, same verdict. Not replayed: the Learned Filter's extra stop/target moves from other bots' decision logs, and its
  entry placement (those already get scored on every decision in the decision log).

WHAT SUPPORTED / WENT AGAINST EACH SETUP
  For each setup: the conditions it had (trend, delta, RSI, session...) and how that group of setups has done in the
  bot's memory by the end of the week (average R; "proven" = passes the Patterns tab's strict test).

SAFE BY DESIGN
  Reads the memory files only, into its own throwaway brains (nothing is saved to the bots' files, no live bot is
  touched, no requests are sent). Writes data/weekly_review/<week>.json + .html and data/weekly_review/latest.json.
  The terminal runs it in a separate low-priority process every Monday 00:30 (your PC's time) for the week just ended;
  `python weekly_review.py` runs it by hand (`--week-end YYYY-MM-DD` for another week, `--quiet` for no output).

  "Incorporating" what a brain learned needs no code change: every live brain already trades with everything it has
  learned (the end-of-week brain IS the one trading next week). This review measures whether that learning helps.
"""

import argparse
import html
import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import math
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

import journal
import trade_brain as tbrain
import trade_memory as tmem

HERE = Path(__file__).resolve().parent
H = 3_600_000
DAY = 24 * H
Z = 2.58                                    # 99%
MIN_PAIRS = 30                              # setups needed before a verdict
GROUP_MIN = 10                              # a condition group needs this many setups to be listed as for/against
FIRST_WEEK_END = "2026-12-14"               # the first automatic review: Monday Dec 14 2026 00:30 (week Dec 7-13)
SHOW_SETUPS = 400                           # setups listed per bot on the page (the .json keeps all)
PAST_FAMILY = ("b3", "b4", "b5", "b6", "b7")   # same as terminal.PAST_FAMILY: what the Learned Filter reads


def bot_list():
    """(key, name, account file name, cfg, kind) for every bot with a brain - the same list terminal.make_bots uses."""
    import strategy_vwap as sv
    import project_clones as clones
    out = [("b2", "VWAP Reversion", "vwap_account.json", sv.CONFIG, "brain")]
    for k, mod, fname, _, _ in clones.CLONES:
        out.append((k, mod.NAME, fname, mod.CONFIG, "learned" if k == "b8" else "brain"))
    return out


def project_file():
    import project as proj
    return "project_account.json", proj.CONFIG


class Frozen:
    """A memory's finished rows, filtered (read only). Looks like a memory to a brain."""

    def __init__(self, rows):
        self.rows = rows

    def finished(self):
        return self.rows


def _rows_of(mem):
    try:
        return [x for x in mem.finished() if x.get("r") is not None and x.get("time") is not None]
    except Exception:
        return []


def load_sources(paper, bots):
    """Every memory each brain reads, loaded straight from the files (read only): key -> dict(own=[...], others=[[...]])."""
    mems, past = {}, {}
    pf, pcfg = project_file()
    files = {k: (f, cfg) for k, _, f, cfg, _ in bots}
    files.setdefault("b3", (pf, pcfg))
    for k, (f, cfg) in files.items():
        acc = paper / f
        mems[k] = _rows_of(tmem.SetupMemory(acc, cfg))
        past[k] = _rows_of(tmem.PastTrades(acc, cfg))
    out = {}
    for k, _, _, cfg, kind in bots:
        others = []
        if kind == "learned":
            others += [mems[j] for j in PAST_FAMILY if j in mems]
        others.append(past.get(k, []))
        out[k] = dict(own=mems.get(k, []), others=others)
    return out


def make_brain(kind, cfg, own, others, upto, drop=None, reuse=None):
    """A throwaway brain as it was at time `upto` (only outcomes finished by then - the same rule the live brain uses,
    applied up front so each question is quick); drop=(t0, t1) also leaves out every setup that appeared in that window.
    reuse: an earlier brain whose per-setup numbers can be borrowed (same numbers, just not worked out twice)."""
    def keep(x):
        return int(x.get("exit_time") or 0) <= upto and (drop is None or not (drop[0] <= int(x["time"]) < drop[1]))
    m = Frozen([x for x in own if keep(x)])
    oth = [Frozen([x for x in o if keep(x)]) for o in others]
    if kind == "learned":
        b = tbrain.LearnedFilter(m, cfg, others=oth)
        b.placement = lambda idx: None        # where to enter/exit doesn't change take-or-skip, and isn't replayed here
    else:
        b = tbrain.Brain(m, cfg)
        b.others = oth
    if reuse is not None and hasattr(reuse, "_rowc"):
        b._rowc, b._code_books = dict(reuse._rowc), reuse._code_books
    b.refresh(upto)
    return b


class _Sig:
    def __init__(self, x):
        self.setup, self.side = x["setup"], x["side"]
        self.entry, self.stop, self.target = float(x["entry"]), float(x["stop"]), float(x["target"])
        self.time = int(x["time"])


def decide(brain, x, now):
    """Would this brain take setup x at time `now`? (True/False, short reason)."""
    feats = x.get("features") or {}
    coin = x.get("coin", "BTC")
    if isinstance(brain, tbrain.LearnedFilter):
        p = brain.plan(coin, _Sig(x), feats, now)
        return bool(p["take"]), p.get("reason", "")
    ok, why, _ = brain.judge(coin, _Sig(x), feats, now)
    return bool(ok), why


M1 = 60_000
M5 = 5 * M1


def load_candles(root, coins=None):
    """coin -> (1m timestamps, closes) from the saved candle files (read only), or nothing for a coin without them."""
    import pandas as pd
    import coins as C
    import fetch_candles as fc
    out = {}
    for coin in (coins or C.COINS):
        try:
            name = fc.file_for("coinbase", C.COINS[coin]["symbol"], "1m").name
            df = pd.read_parquet(Path(root) / "data" / name, columns=["timestamp", "close"])
            df = df.sort_values("timestamp").drop_duplicates("timestamp")
            out[coin] = (df["timestamp"].to_numpy(dtype=np.int64), df["close"].to_numpy(dtype=float))
        except Exception:
            pass
    return out


def exit_points(x, candles):
    """The 5m closes while setup x was still open (before its plain outcome): [(time, price)], or None without candles.
    Only the moments at least EXIT_MIN_R in profit are kept - the brain never banks a profit below that."""
    c = candles.get(x.get("coin", "BTC"))
    if c is None:
        return None
    ts, cl = c
    start, end = int(x.get("start") or x["time"]), int(x.get("exit_time") or 0)
    if not len(ts) or ts[0] > start or ts[-1] + M1 < end:
        return None                                       # the candles don't cover this setup's whole life
    a, b = np.searchsorted(ts, start, side="left"), np.searchsorted(ts, end - M1, side="left")
    t_end = ts[a:b] + M1                                  # each candle's close time; the one that hit stop/target is left out
    px = cl[a:b]
    keep = (t_end % M5) == 0
    risk = abs(float(x["entry"]) - float(x["stop"]))
    if risk <= 0:
        return []
    s = 1 if x["side"] == "long" else -1
    m = s * (px - float(x["entry"])) / risk
    keep &= m >= tbrain.EXIT_MIN_R
    return list(zip(t_end[keep].tolist(), px[keep].tolist()))


def exit_with(brain, x, points, cfg, asked_at):
    """(R, banked?, reason): the setup played with this brain's exit check on each 5m close it was open.
    The same question as the live Brain.exit_check (tested to give identical answers), asked of the brain as it was at
    `asked_at`; the similar past setups depend only on the setup, so they're looked up once, not at every 5m close."""
    r0 = float(x["r"])
    feats = x.get("features") or {}
    if not points or not feats:
        return r0, False, ""
    brain.refresh(asked_at)
    if len(brain.rows) < tbrain.MIN_MEMORY:
        return r0, False, ""
    entry, risk = float(x["entry"]), abs(float(x["entry"]) - float(x["stop"]))
    if risk <= 0:
        return r0, False, ""
    s = 1 if x["side"] == "long" else -1
    idx = brain.similar(x.get("coin", "BTC"), x["setup"], x["side"], feats, k=4 * tbrain.K)
    best = brain.best_r[idx]
    for t, px in points:
        if not px:
            continue
        m = s * (px - entry) / risk
        if m < tbrain.EXIT_MIN_R:
            continue
        got = idx[best >= m]
        if len(got) < tbrain.MIN_SIMILAR:
            continue
        w = brain.w[got]
        W = float(w.sum())
        k_stop = float(w[brain.res[got] == "stop"].sum())
        lo, _ = tbrain.wilson(k_stop, W)
        if lo > 0.5:
            return (float(tmem.r_at(x, px, cfg)), True,
                    f"the brain banked +{m:.1f}R: of {len(got)} similar past setups that got this far, "
                    f"{k_stop / W:.0%} still ended at the stop")
    return r0, False, ""


def factors(report, x):
    """(supporting, against): the setup's condition groups with how they've done in memory, best/worst first."""
    sup, against = [], []
    if not report:
        return sup, against
    f = x.get("features") or {}
    row = dict(coin=x.get("coin", "BTC"), setup=x.get("setup"), side=x.get("side"))
    by_title = {fe["title"]: fe for fe in report.get("features", [])}
    for key, title, _, bucket in journal.PATTERN_FEATURES:
        try:
            name = bucket(row.get(key) if key in row else f.get(key))
        except Exception:
            name = None
        fe = by_title.get(title)
        if name is None or fe is None:
            continue
        g = next((g for g in fe["groups"] if g["name"] == name), None)
        if g is None or g["n"] < GROUP_MIN:
            continue
        item = dict(what=f"{title}: {name}", avg_r=round(g["avg_r"], 3), n=g["n"],
                    proven=g["verdict"] in ("take", "avoid"))
        if g["avg_r"] > 0:
            sup.append(item)
        elif g["avg_r"] < 0:
            against.append(item)
    sup.sort(key=lambda i: (-i["proven"], -i["avg_r"]))
    against.sort(key=lambda i: (-i["proven"], i["avg_r"]))
    return sup[:5], against[:5]


def paired(a, b):
    """b minus a per setup: total, mean, 99% range of the mean, and the verdict."""
    d = np.asarray(b, dtype=float) - np.asarray(a, dtype=float)
    n = len(d)
    if n == 0:
        return dict(n=0, total=0.0, mean=0.0, lo=None, hi=None, changed=0, verdict="no setups")
    mean = float(d.mean())
    sd = float(d.std(ddof=1)) if n > 1 else 0.0
    half = Z * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (mean - half, mean + half) if half is not None else (None, None)
    changed = int((d != 0).sum())
    if n < MIN_PAIRS:
        v = f"too few setups to tell ({n} of {MIN_PAIRS})"
    elif changed == 0:
        v = "no change: it made the same calls"
    elif lo is not None and lo > 0:
        v = "smarter, beyond luck"
    elif hi is not None and hi < 0:
        v = "worse, beyond luck"
    else:
        v = "can't tell from luck yet"
    return dict(n=n, total=float(d.sum()), mean=mean, lo=lo, hi=hi, changed=changed, verdict=v)


def arm_stats(takes, rs):
    takes, rs = np.asarray(takes, dtype=bool), np.asarray(rs, dtype=float)
    n_take = int(takes.sum())
    total = float(rs[takes].sum()) if n_take else 0.0
    right = int(((takes & (rs > 0)) | (~takes & (rs <= 0))).sum())
    return dict(taken=n_take, skipped=int(len(rs) - n_take), total_r=total,
                avg_r=total / n_take if n_take else None, right_calls=right / len(rs) if len(rs) else None,
                avoided_r=float(rs[~takes].sum()) if len(rs) - n_take else 0.0)


def review_bot(key, name, cfg, kind, src, w0, w1, pause=0.0, candles=None):
    """Replays one bot's week. w0/w1: week start/end (ms). candles: coin -> 1m (timestamps, closes) for the exit replay."""
    week = sorted((x for x in src["own"] if w0 <= int(x["time"]) < w1 and x.get("result") in ("target", "stop", "time")),
                  key=lambda x: int(x["time"]))
    out = dict(key=key, name=name, setups=len(week), taken_live=sum(x.get("skip_kind") == "taken" for x in week))
    if not week:
        out["verdict"] = "no finished setups this week"
        return out
    rs = [float(x["r"]) for x in week]
    days = [(w0 + d * DAY, w0 + (d + 1) * DAY) for d in range(7)]

    own, oth = src["own"], src["others"]
    pts = [exit_points(x, candles or {}) for x in week]
    ex = {k: [None] * len(week) for k in ("start", "during", "end_fair", "end_peek")}
    start = make_brain(kind, cfg, own, oth, w0)
    start_calls = [decide(start, x, w0) for x in week]
    ex["start"] = [exit_with(start, x, p, cfg, w0) for x, p in zip(week, pts)]
    out["memory_start"] = len(start.rows)
    time.sleep(pause)
    end = make_brain(kind, cfg, own, oth, w1, reuse=start)
    peek_calls = [decide(end, x, w1) for x in week]
    ex["end_peek"] = [exit_with(end, x, p, cfg, w1) for x, p in zip(week, pts)]
    out["memory_end"] = len(end.rows)

    during_calls, fair_calls = [None] * len(week), [None] * len(week)
    for d0, d1 in days:
        idx = [i for i, x in enumerate(week) if d0 <= int(x["time"]) < d1]
        if not idx:
            continue
        b = make_brain(kind, cfg, own, oth, d0, reuse=end)
        for i in idx:
            during_calls[i] = decide(b, week[i], d0)
            ex["during"][i] = exit_with(b, week[i], pts[i], cfg, d0)
        time.sleep(pause)
        fb = make_brain(kind, cfg, own, oth, w1, drop=(d0, d1), reuse=end)
        for i in idx:
            fair_calls[i] = decide(fb, week[i], w1)
            ex["end_fair"][i] = exit_with(fb, week[i], pts[i], cfg, w1)
        time.sleep(pause)

    rep0, rep1 = (start.report or {}), (end.report or {})

    def names(rep):
        return {f"{g['feature']}: {g['group']} {'wins' if kind_ == 'take' else 'loses'}"
                for kind_ in ("take", "avoid") for g in rep.get(kind_, [])}
    n0, n1 = names(rep0), names(rep1)
    out["learned"] = sorted(n1 - n0)
    out["dropped"] = sorted(n0 - n1)

    take = {k: [c[0] for c in v] for k, v in
            (("rules", [(True, "")] * len(week)), ("start", start_calls), ("during", during_calls),
             ("end_fair", fair_calls), ("end_peek", peek_calls))}
    score = {k: [r if t else 0.0 for t, r in zip(v, rs)] for k, v in take.items()}
    out["arms"] = {k: arm_stats(v, rs) for k, v in take.items()}
    out["improvement"] = paired(score["start"], score["end_fair"])          # the headline: start vs end, fairly
    out["vs_during"] = paired(score["during"], score["end_fair"])
    out["vs_rules"] = paired(score["rules"], score["end_fair"])
    out["verdict"] = out["improvement"]["verdict"]

    # exits: every setup played as if taken, with each brain's "bank the profit now?" check on each 5m close
    exr = {k: [e[0] for e in v] for k, v in ex.items()}
    out["exits"] = dict(
        covered=sum(p is not None for p in pts), no_candles=sum(p is None for p in pts),
        reached=sum(bool(p) for p in pts),                # setups that got at least +0.5R before ending (the only ones it can bank)
        arms={k: dict(banked=sum(e[1] for e in v), total_r=float(sum(exr[k])),
                      vs_plain=float(sum(exr[k]) - sum(rs))) for k, v in ex.items()},
        improvement=paired(exr["start"], exr["end_fair"]),
        vs_plain=paired(rs, exr["end_fair"]),
        vs_during=paired(exr["during"], exr["end_fair"]))
    out["exit_verdict"] = out["exits"]["improvement"]["verdict"]
    # both together: what the setups made with each brain deciding the entry AND the exit
    both = {k: [er if t else 0.0 for t, er in zip(take[k], exr[k])] for k in ("start", "during", "end_fair", "end_peek")}
    out["both"] = dict(totals={k: float(sum(v)) for k, v in both.items()}, rules_plain=float(sum(rs)),
                       improvement=paired(both["start"], both["end_fair"]))

    lst = []
    for i, x in enumerate(week):
        sup, ag = factors(rep1, x)
        lst.append(dict(time=int(x["time"]), coin=x.get("coin", "BTC"), setup=x["setup"], side=x["side"],
                        live=x.get("skip_kind"), result=x["result"], r=round(rs[i], 3),
                        start=start_calls[i][0], during=during_calls[i][0], end=fair_calls[i][0],
                        end_why=fair_calls[i][1], supporting=sup, against=ag,
                        exit_start=_ex(ex["start"][i]), exit_end=_ex(ex["end_fair"][i]),
                        exit_why=ex["end_fair"][i][2] or ex["start"][i][2]))
    out["list"] = lst
    return out


def _ex(e):
    """An exit replay result for the setup list: the R if a brain banked it early, else None (it ran to its plan)."""
    return round(e[0], 3) if e[1] else None


def week_bounds(week_end=None):
    """(start, end) in ms: the 7 days ending at the most recent Monday 00:00 (local time), or at `week_end`'s 00:00."""
    if week_end:
        end = datetime.strptime(week_end, "%Y-%m-%d")
    else:
        now = datetime.now()
        end = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=7)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def run(root=None, week_end=None, say=print, pause=0.2):
    root = Path(root) if root else HERE
    paper = root / "data" / "paper"
    w0, w1 = week_bounds(week_end)
    bots = bot_list()
    t_start = time.time()
    srcs = load_sources(paper, bots)
    candles = load_candles(root)
    results = []
    for k, name, _, cfg, kind in bots:
        try:
            res = review_bot(k, name, cfg, kind, srcs[k], w0, w1, pause=pause, candles=candles)
        except Exception as e:                            # one bot's problem never stops the others
            res = dict(key=k, name=name, setups=0, verdict=f"couldn't review: {type(e).__name__}: {e}")
        results.append(res)
        imp = res.get("improvement")
        say(f"  {name}: {res['setups']} setups - {res['verdict']}"
            + (f" ({imp['total']:+.2f}R over the week's setups)" if imp and imp["n"] else "")
            + (f"; exits: {res['exit_verdict']} ({res['exits']['improvement']['total']:+.2f}R)" if res.get("exits") else ""))
    rep = dict(week_start=w0, week_end=w1, made=int(time.time() * 1000), took_s=round(time.time() - t_start, 1),
               bots=results)
    out = root / "data" / "weekly_review"
    out.mkdir(parents=True, exist_ok=True)
    stem = datetime.fromtimestamp(w1 / 1000).strftime("%Y-%m-%d")
    _write(out / f"{stem}.json", json.dumps(rep))
    _write(out / f"{stem}.html", page(rep))
    _write(out / "latest.json", json.dumps(dict(week_end=w1, file=f"{stem}.html", made=rep["made"],
                                                summary=[dict(key=b["key"], name=b["name"], verdict=b["verdict"],
                                                              exit_verdict=b.get("exit_verdict"), setups=b["setups"])
                                                         for b in results])))
    say(f"  weekly review written: data/weekly_review/{stem}.html ({rep['took_s']}s)")
    return rep


def _write(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    atomic_replace(tmp, path)


def due(root=None, now=None):
    """True when last week's review hasn't been written yet and it's past Monday 00:30 local time."""
    root = Path(root) if root else HERE
    now = now or datetime.now()
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    if now < monday + timedelta(minutes=30) or monday < datetime.strptime(FIRST_WEEK_END, "%Y-%m-%d"):
        return False
    return not (root / "data" / "weekly_review" / f"{monday.strftime('%Y-%m-%d')}.json").exists()


# ------------------------------------------------------------------ the page ------------------------------------------------------------------
def _r(v):
    return "–" if v is None else f"{v:+.2f}R"


def _pct(v):
    return "–" if v is None else f"{v:.0%}"


ARM_NAMES = (("rules", "Rules only (take everything)"), ("start", "Start-of-week brain"),
             ("during", "During the week (refreshed daily)"), ("end_fair", "End-of-week brain (fair)"),
             ("end_peek", "End-of-week brain (peeking - for comparison only)"))


def page(rep):
    e = html.escape
    d0 = datetime.fromtimestamp(rep["week_start"] / 1000).strftime("%a %b %d")
    d1 = datetime.fromtimestamp((rep["week_end"] - 1) / 1000).strftime("%a %b %d, %Y")
    parts = [f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Weekly brain review · {e(d1)}</title><style>
body{{font:14px/1.45 system-ui,sans-serif;background:#0f1216;color:#d8dde3;margin:0;padding:16px;max-width:1100px}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 6px;border-top:1px solid #2a3038;padding-top:16px}}
.muted{{color:#8a939e}} table{{border-collapse:collapse;width:100%;margin:8px 0}} td,th{{padding:4px 8px;border-bottom:1px solid #222830;text-align:left;vertical-align:top}}
th{{color:#8a939e;font-weight:500}} .good{{color:#4cc38a}} .bad{{color:#e5675f}} .tag{{display:inline-block;padding:1px 6px;border-radius:8px;background:#222a33;margin:1px 2px;font-size:12px}}
.box{{background:#161b21;border:1px solid #262d36;border-radius:8px;padding:10px 12px;margin:8px 0}} details summary{{cursor:pointer;color:#9fb3c8}} .wrap{{overflow-x:auto}}
</style></head><body><h1>Weekly brain review</h1>
<div class="muted">{e(d0)} – {e(d1)} · made {e(datetime.fromtimestamp(rep['made'] / 1000).strftime('%a %b %d %I:%M %p'))} · took {rep['took_s']}s</div>
<div class="box">Each bot's setups from the week (taken or not) are replayed through its brain as it was at the start of the week,
as it was during the week, and as it is now. Taken = the setup's plain outcome in R after costs; skipped = 0.
The fair end-of-week brain never judges a day whose answers it learned from. "Smarter" needs the gain's 99% range above 0.<br>
<b>Exits:</b> every setup is also played minute by minute on the saved 1m candles, as if taken, and on each 5-minute close
each brain is asked the live question "bank the profit now?" (only from +0.5R). Banked = closed there after costs; otherwise
it runs to its stop, target or time limit.</div>
<div class="wrap"><table><tr><th>Bot</th><th>Setups</th><th>Entries: start → end</th><th>Entries verdict</th>
<th>Exits: start → end</th><th>Exits verdict</th></tr>"""]
    cls = lambda v: "good" if "smarter" in (v or "") else "bad" if "worse" in (v or "") else "muted"
    for b in rep["bots"]:
        imp = b.get("improvement") or {}
        ei = (b.get("exits") or {}).get("improvement") or {}
        parts.append(f"<tr><td>{e(b['name'])}</td><td>{b['setups']}</td><td>{_r(imp.get('total')) if imp.get('n') else '–'}</td>"
                     f"<td class='{cls(b['verdict'])}'>{e(b['verdict'])}</td>"
                     f"<td>{_r(ei.get('total')) if ei.get('n') else '–'}</td>"
                     f"<td class='{cls(b.get('exit_verdict'))}'>{e(b.get('exit_verdict') or '–')}</td></tr>")
    parts.append("</table></div>")
    for b in rep["bots"]:
        parts.append(f"<h2>{e(b['name'])}</h2>")
        if "arms" not in b:
            parts.append(f"<div class='muted'>{e(b['verdict'])}</div>")
            continue
        imp = b["improvement"]
        rng = f" (likely {_r(imp['lo'])} to {_r(imp['hi'])} per setup)" if imp.get("lo") is not None else ""
        parts.append(f"<div class='muted'>{b['setups']} setups ({b['taken_live']} taken live) · memory {b.get('memory_start', 0)} → "
                     f"{b.get('memory_end', 0)} finished setups</div>"
                     f"<div class='box'><b>{e(b['verdict'])}</b>: the end-of-week brain made {imp['changed']} different calls "
                     f"from the start-of-week brain, worth {_r(imp['total'])} over the week ({_r(imp['mean'])} per setup{rng}).<br>"
                     f"vs how it traded during the week: {_r(b['vs_during']['total'])} ({e(b['vs_during']['verdict'])}) · "
                     f"vs the rules alone: {_r(b['vs_rules']['total'])} ({e(b['vs_rules']['verdict'])})</div>")
        parts.append("<table><tr><th>Who decides</th><th>Taken</th><th>Skipped</th><th>Total</th><th>Per taken setup</th>"
                     "<th>Right calls</th><th>R it skipped</th></tr>")
        for k, label in ARM_NAMES:
            a = b["arms"][k]
            parts.append(f"<tr><td>{e(label)}</td><td>{a['taken']}</td><td>{a['skipped']}</td><td>{_r(a['total_r'])}</td>"
                         f"<td>{_r(a['avg_r'])}</td><td>{_pct(a['right_calls'])}</td><td>{_r(a['avoided_r'])}</td></tr>")
        parts.append("</table>")
        x_ = b.get("exits")
        if x_:
            ei = x_["improvement"]
            rng = f" (likely {_r(ei['lo'])} to {_r(ei['hi'])} per setup)" if ei.get("lo") is not None else ""
            parts.append(f"<div class='box'><b>Exits: {e(b['exit_verdict'])}</b>. {x_['reached']} of {x_['covered']} setups got to +0.5R "
                         f"or more before ending (only those can be banked early)"
                         + (f"; {x_['no_candles']} had no saved candles to replay" if x_["no_candles"] else "")
                         + f". The end-of-week brain's exits vs the start-of-week brain's: {_r(ei['total'])}{rng}. "
                         f"vs never banking early: {_r(x_['vs_plain']['total'])} ({e(x_['vs_plain']['verdict'])}).</div>")
            parts.append("<div class='wrap'><table><tr><th>Whose exits</th><th>Banked early</th><th>Total (every setup, as if taken)</th>"
                         "<th>vs never banking early</th></tr>")
            for k, label in ARM_NAMES[1:]:
                a = x_["arms"][k]
                parts.append(f"<tr><td>{e(label)}</td><td>{a['banked']}</td><td>{_r(a['total_r'])}</td><td>{_r(a['vs_plain'])}</td></tr>")
            parts.append("</table></div>")
            bt = b["both"]
            parts.append(f"<div class='muted'>Entries and exits together: start-of-week brain {_r(bt['totals']['start'])}, "
                         f"end-of-week brain (fair) {_r(bt['totals']['end_fair'])}, rules alone {_r(bt['rules_plain'])} "
                         f"({e(bt['improvement']['verdict'])}).</div>")
        if b.get("learned") or b.get("dropped"):
            parts.append("<div>" + "".join(f"<span class='tag good'>learned: {e(x)}</span>" for x in b["learned"])
                         + "".join(f"<span class='tag bad'>dropped: {e(x)}</span>" for x in b["dropped"]) + "</div>")
        lst = b["list"]
        changed = [x for x in lst if x["start"] != x["end"] or x.get("exit_start") != x.get("exit_end")]
        parts.append(f"<details{' open' if changed else ''}><summary>{len(changed)} setups where the brain changed its mind</summary>"
                     + _setup_table(changed[:SHOW_SETUPS]) + "</details>")
        parts.append(f"<details><summary>Every setup this week ({len(lst)}{', newest ' + str(SHOW_SETUPS) + ' shown' if len(lst) > SHOW_SETUPS else ''})"
                     f"</summary>" + _setup_table(lst[-SHOW_SETUPS:]) + "</details>")
    parts.append("</body></html>")
    return "".join(parts)


def _setup_table(rows):
    e = html.escape
    if not rows:
        return "<div class='muted'>none</div>"
    yn = lambda v: "–" if v is None else ("take" if v else "<span class='bad'>skip</span>")
    xs = lambda v: "held" if v is None else f"banked {v:+.2f}R"
    out = ["<div class='wrap'><table><tr><th>When</th><th>Setup</th><th>Live</th><th>Outcome</th><th>Start</th><th>During</th><th>End</th>"
           "<th>Exit: start / end</th><th>For it</th><th>Against it</th></tr>"]
    for x in rows:
        tag = lambda i: (f"<span class='tag'>{'✓ ' if i['proven'] else ''}{e(i['what'])} {i['avg_r']:+.2f}R</span>")
        out.append(f"<tr><td>{e(datetime.fromtimestamp(x['time'] / 1000).strftime('%a %H:%M'))}</td>"
                   f"<td>{e(x['coin'])} {e(x['setup'])} {e(x['side'])}</td><td>{e(str(x['live']))}</td>"
                   f"<td class='{'good' if x['r'] > 0 else 'bad'}'>{e(x['result'])} {x['r']:+.2f}R</td>"
                   f"<td>{yn(x['start'])}</td><td>{yn(x['during'])}</td><td title='{e(x.get('end_why') or '')}'>{yn(x['end'])}</td>"
                   f"<td title='{e(x.get('exit_why') or '')}'>{xs(x.get('exit_start'))} / {xs(x.get('exit_end'))}</td>"
                   f"<td>{''.join(tag(i) for i in x['supporting']) or '–'}</td><td>{''.join(tag(i) for i in x['against']) or '–'}</td></tr>")
    out.append("</table></div>")
    return "".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Weekly brain review: start-of-week vs end-of-week brain on the week's setups")
    ap.add_argument("--week-end", help="YYYY-MM-DD: the Monday the week ends on (default: the most recent Monday)")
    ap.add_argument("--root", help=argparse.SUPPRESS)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    say = (lambda *_: None) if a.quiet else print
    say("Weekly brain review")
    run(a.root, a.week_end, say=say)
    return 0


if __name__ == "__main__":
    sys.exit(main())
