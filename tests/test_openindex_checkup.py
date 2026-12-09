"""openindex_checkup.py + the scoreboard history: checkup reports -> one channel thread per problem, cleared when
a newer report no longer has it; a stopped data check / failed backup is reported; never posts twice; one history
row per day. Throwaway folder and a fake OpenIndex - nothing is sent anywhere."""
import _setup  # noqa: F401
import json, os, tempfile, time
from pathlib import Path
import openindex_checkup as oc
import sync_openindex as so

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

tmp = Path(tempfile.mkdtemp(prefix="oic_test_"))
oc.DATA, oc.BOARD, oc.LOG = tmp, tmp / "openindex_board.json", tmp / "log.txt"
NOW = 1_800_000_000_000
def report(at, issues):
    (tmp / "data_check.json").write_text(json.dumps(dict(at=at, issues=issues)))
def backup(**k):
    (tmp / "backup_status.json").write_text(json.dumps(dict(dict(at=NOW // 1000 - 3600, ok=True, cloud_error=None), **k)))

posts, patches, seq = [], [], [0]
def fake_call(method, path, body=None, tok=None):
    if method == "POST":
        seq[0] += 1; posts.append((path, body)); return 201, {"post": {"seq": seq[0]}}
    patches.append((path, body)); return 200, {}

# nothing to report
report(NOW - 60_000, [dict(coin="BTC", area="candles", level="info", text="1m: 47 candles Coinbase has no data for")])
backup()
new, cl = oc.run_board(NOW, call=fake_call, tok="t", say=lambda s: None)
check("info-level notes aren't posted", not new and not posts, posts)

# a warning appears
gap = dict(coin="ETH", area="candles", level="warn", text="5m: 3 candles missing (Dec 09 01:00-01:15 UTC)")
report(NOW, [gap])
new, cl = oc.run_board(NOW, call=fake_call, tok="t", say=lambda s: None)
check("a new warning becomes one post", len(posts) == 1 and len(new) == 1, posts)
body = posts[0][1]
check("posted to the trading-bot-ops channel", posts[0][0] == "/api/channels/trading_bot_ops_ogx0zh/posts")
check("labelled kind=finding, status=open, with coin/area/level", body["labels"] == dict(
    kind="finding", status="open", source="data_check", level="warn", area="candles", coin="ETH"), body["labels"])
check("the text says what's wrong", "ETH · candles" in body["markdown"] and "3 candles missing" in body["markdown"])

# same problem again, numbers changed: no second post
report(NOW + 1_800_000, [dict(gap, text="5m: 4 candles missing (Dec 09 01:00-01:20 UTC)")])
oc.run_board(NOW + 1_800_000, call=fake_call, tok="t", say=lambda s: None)
check("the same problem with new counts isn't posted again", len(posts) == 1, len(posts))

# report is old (terminal stopped): problem NOT cleared, but 'data check stopped' is posted
oc.run_board(NOW + 5 * 3600_000, call=fake_call, tok="t", say=lambda s: None)
check("a stale report posts 'data check hasn't run'", len(posts) == 2 and "hasn't run since" in posts[1][1]["markdown"], posts[-1])
check("...and doesn't clear problems it can't see", any("candles missing" in v["text"] for v in oc.load_board()["open"].values()))

# fresh report without the gap: gap and 'stale' both cleared
report(NOW + 6 * 3600_000, [])
new, cl = oc.run_board(NOW + 6 * 3600_000, call=fake_call, tok="t", say=lambda s: None)
check("problems gone from a fresh report are cleared", len(cl) == 2 and not oc.load_board()["open"], cl)
check("cleared threads get a reply and status=resolved", any(b.get("replyTo") == 1 for _, b in posts)
      and ("/api/channels/trading_bot_ops_ogx0zh/posts/1", {"labels": {"status": "resolved"}}) in patches, patches)

# backups
backup(ok=False, error="disk full")
oc.run_board(NOW + 6 * 3600_000, call=fake_call, tok="t", say=lambda s: None)
check("a failed backup is posted as bad", "backup failed" in posts[-1][1]["markdown"] and posts[-1][1]["labels"]["level"] == "bad")
backup(cloud_error="[Errno 13] denied: 'C:\\Users\\someone\\OneDrive\\Trading-Bot backups\\x.zip'")
p, _ = oc.current_problems(NOW)
txt = next(x["text"] for x in p.values() if "OneDrive copy" in x["text"])
check("PC paths are cut out of error messages", "someone" not in txt and "~" in txt, txt)
backup(at=(NOW - 40 * 3600_000) // 1000)
p, _ = oc.current_problems(NOW)
check("no backup for 36h+ is a problem", any("No backup since" in x["text"] for x in p.values()))

# flood guard
report(NOW, [dict(coin="BTC", area="prices", level="bad", text=f"exchange {chr(65 + i)} disagrees") for i in range(15)])
backup()
before = len(posts)
oc.run_board(NOW, call=fake_call, tok="t", say=lambda s: None)
roots = [b for _, b in posts[before:] if "replyTo" not in b]     # (the cleared backup's reply isn't a new thread)
check("15 new problems -> at most 10 posts + 1 summary", len(roots) == oc.MAX_NEW_PER_RUN + 1, len(roots))

# dry run sends and saves nothing
report(NOW, [dict(coin="SOL", area="futures", level="warn", text="no delta")])
saved = oc.BOARD.read_text()
n = len(posts)
oc.run_board(NOW, dry_run=True, call=fake_call, tok="t", say=lambda s: None)
check("dry run: no posts, board file unchanged", len(posts) == n and oc.BOARD.read_text() == saved)

# only problem text goes out
blob = json.dumps(posts)
check("only problem text is posted: no data files, paths or keys", not any(w in blob.lower() for w in
      ("parquet", "jsonl", "\\\\users", "apikey", "coinalyze_key")), blob[:200])

# ---- scoreboard history
s1 = {"Bot A": dict(all=dict(trades=3, wins=1, win_rate=33.3, net_pnl=-10.0), coins={})}
s2 = {"Bot A": dict(all=dict(trades=5, wins=3, win_rate=60.0, net_pnl=25.5), coins={})}
day = 86_400
h = so.with_today({}, s1, now=0)
h = so.with_today(h, s2, now=100)               # same day: replaced
check("one history row per day (later run replaces it)", h == {"1970-01-01": {"Bot A": [5, 60.0, 25.5]}}, h)
h = so.with_today(h, s1, now=day)
check("a new day adds a row", list(h) == ["1970-01-01", "1970-01-02"], h)
md = so.render(s2, now=day, history=h)
check("page shows history newest first", md.index("1970-01-02") < md.index("1970-01-01") and "+$25.50 · 5 · 60%" in md, md[-300:])
so.save_history(h, tmp / "hist.json")
check("history saves and loads", so.load_history(tmp / "hist.json") == h)

# the scoreboard run only saves history after the page update worked
so.HISTORY, so.STATE, so.PAPER = tmp / "h2.json", tmp / "state.json", tmp
so.active_bots = lambda: []
so.run(dry_run=True, say=lambda s: None)
check("dry run doesn't write history", not (tmp / "h2.json").exists())
so.publish = lambda md, data: (_ for _ in ()).throw(SystemExit("refused"))
try:
    so.run(say=lambda s: None)
except SystemExit:
    pass
check("a refused update doesn't write history", not (tmp / "h2.json").exists())
so.publish = lambda md, data: ("slug", "updated")
so.run(say=lambda s: None)
check("a good update writes history", (tmp / "h2.json").exists())

# main(): one failing step doesn't stop the other, exit code says so
calls = []
oc.run_board = lambda **k: (_ for _ in ()).throw(RuntimeError("offline"))
so.run = lambda **k: calls.append("score") or 0
check("board failing -> scoreboard still runs, exit 1", oc.main([]) == 1 and calls == ["score"], calls)

print(f"\n{sum(R)}/{len(R)} passed")
