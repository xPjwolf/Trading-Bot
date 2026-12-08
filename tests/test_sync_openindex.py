"""sync_openindex.py: reads paper accounts (+ their archives) read-only, counts trades/wins/P&L per bot and coin,
sends only those numbers, and never stops the terminal from saving its files. Runs in a throwaway folder."""
import _setup  # noqa: F401
import json, os, tempfile
from pathlib import Path
import sync_openindex as so

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

tmp = Path(tempfile.mkdtemp(prefix="oi_test_"))
paper = tmp / "paper"
paper.mkdir()
T = lambda coin, pnl, **k: dict(coin=coin, pnl=pnl, r=pnl / 100, entry=123.45, setup="x", **k)
old = [T("BTC", 50), T("ETH", -20)]
new = [T("BTC", -10), T(None, 30), T("SOL", 0)]
(paper / "a_account_archive.jsonl").write_text("".join(json.dumps(x) + "\n" for x in old) + json.dumps(T("ZEC", 999)) + "\n")
(paper / "a_account.json").write_text(json.dumps(dict(equity=1, start=1, open=[T("ETH", 5)], closed=new, archived=2)))
(paper / "b_account.json").write_text(json.dumps(dict(equity=1, start=1, open=[], closed=[])))
for p in paper.iterdir():
    os.utime(p, (os.path.getmtime(p) - 60,) * 2)      # quiet files (the reader waits for a file to sit still)
bots = [("a_account.json", "Bot A"), ("b_account.json", "Bot B"), ("missing_account.json", "Gone")]

s = so.summarize(paper, bots)
check("missing account files are skipped", list(s) == ["Bot A", "Bot B"], list(s))
a = s["Bot A"]["all"]
check("archive's first `archived` lines + file's closed trades (extra archive lines ignored, open trades ignored)",
      a["trades"] == 5, a)
check("wins = P&L above 0", a["wins"] == 2, a)
check("win rate", a["win_rate"] == 40.0, a)
check("net P&L", a["net_pnl"] == 50.0, a)
c = s["Bot A"]["coins"]
check("per coin, no coin = BTC", c["BTC"] == dict(trades=3, wins=2, win_rate=66.7, net_pnl=70.0), c)
check("ZEC beyond the archived count isn't counted", "ZEC" not in c, c)
check("a bot with no trades shows zeros", s["Bot B"]["all"] == dict(trades=0, wins=0, win_rate=0.0, net_pnl=0.0))

md = so.render(s, now=0)
check("page has the bot table and the coin table", "| Bot A | 5 | 2 | 40.0% | +$50.00 |" in md and "| Bot A | ETH | 1 | 0 | 0.0% | -$20.00 |" in md, md)
blob = md + json.dumps(dict(so.META, bots=s))
check("nothing but the summary numbers is sent (no prices, setups or R)", "123.45" not in blob and "setup" not in blob
      and '"r"' not in blob, blob[:300])

# reading never leaves the file held: the terminal's save (temp file swapped in) works right after
f = paper / "a_account.json"
data = so.read_shared(f)
check("read_shared returns the file's bytes", data == f.read_bytes())
tmpf = f.with_suffix(".tmp"); tmpf.write_text("{}")
try:
    tmpf.replace(f); ok = True
except PermissionError:
    ok = False
check("the terminal can swap in a new account file right after a read", ok)
import time as _t
t0 = _t.time(); so.read_shared(f, settle_s=0.4)
check("a file that just changed is left alone until it sits still", _t.time() - t0 >= 0.3, _t.time() - t0)

# a half-written file is retried, then gives up loudly rather than inventing numbers
(paper / "bad_account.json").write_text("{not json")
os.utime(paper / "bad_account.json", (_t.time() - 60,) * 2)
try:
    so.load_closed(paper / "bad_account.json", tries=2); raised = False
except ValueError:
    raised = True
check("an unreadable account file raises instead of reporting wrong numbers", raised)

# dry run sends nothing
so.PAPER, so.STATE = paper, tmp / "openindex_sync.json"
for p in paper.iterdir():
    os.utime(p, (_t.time() - 60,) * 2)
so.active_bots = lambda: bots
sent = []
so.call = lambda *a, **k: sent.append(a) or (500, None)
check("dry run returns 0", so.main(["--dry-run"]) == 0)
check("dry run makes no network call", not sent)
check("dry run read the test folder, not the real data", so.summarize().keys() == {"Bot A", "Bot B"}, so.summarize().keys())

print(f"\n{sum(R)}/{len(R)} passed")
