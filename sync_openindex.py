"""
sync_openindex.py - copies a short scoreboard of the paper bots to one PRIVATE OpenIndex page.

    python sync_openindex.py --dry-run     # work the numbers out and print the page; sends nothing
    python sync_openindex.py               # update the private page (free once it exists)

What it sends: per bot, and per bot + coin, only the number of closed trades, wins, win rate and net P&L.
Nothing else leaves the PC: no trade list, no prices, no data files, never a key file.
The page also shows a History table: one row per day (net P&L, trades, win rate per bot), kept in
data/openindex_history.json.

Read only: it never writes to data/paper/. Windows won't let the terminal swap in a newly saved account file while
any program has it open, so each file is read in one go (about a millisecond, shared open) and only once it has
sat unchanged for a second, which keeps the chance of ever getting in the terminal's way tiny. The page's slug is remembered in
data/openindex_sync.json (data/ never goes to GitHub).

Login: run `npx @openindex/openindexwiki login` once (it saves a key in ~/.openindex/wiki.json), or set
OPENINDEX_WIKI_TOKEN. The key is only ever sent to https://www.openindex.ai.
"""

import argparse
import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAPER = HERE / "data" / "paper"
STATE = HERE / "data" / "openindex_sync.json"
HISTORY = HERE / "data" / "openindex_history.json"   # one scoreboard row per day (stays on this PC, backed up with data/)
API = os.environ.get("OPENINDEX_WIKI_URL", "https://www.openindex.ai").rstrip("/")
TITLE = "trading-bot-journal-summary"
META = {"type": "journal-summary", "repo": "Trading-Bot"}

# the bots running now: account file -> name (Project's copies come from project_clones.CLONES)
BASE_BOTS = [("vwap_account.json", "VWAP Reversion"), ("project_account.json", "Project")]


def active_bots():
    bots = list(BASE_BOTS)
    try:
        import project_clones
        bots += [(fname, r.NAME) for _k, r, fname, *_ in project_clones.CLONES]
    except Exception as e:                       # the scoreboard still works for the two base bots
        print(f"  (couldn't list Project's copies: {e})", file=sys.stderr)
    return bots


def read_shared(path, settle_s=1.0, max_wait_s=5.0):
    """Read a whole file in one quick go, after it has sat unchanged for `settle_s` (the terminal saves right after a
    trade changes, so a quiet file is one it isn't about to swap). Holds the file open only while reading."""
    path = Path(path)
    end = time.time() + max_wait_s
    while settle_s and time.time() < end:
        age = time.time() - path.stat().st_mtime         # FileNotFoundError here = no such account, as wanted
        if age >= settle_s:
            break
        time.sleep(min(settle_s - age, 0.5) + 0.05)
    if os.name != "nt":
        return path.read_bytes()
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    GENERIC_READ, SHARE_ALL, OPEN_EXISTING = 0x80000000, 0x1 | 0x2 | 0x4, 3
    h = k32.CreateFileW(str(path), GENERIC_READ, SHARE_ALL, None, OPEN_EXISTING, 0x80, None)
    if h in (None, wintypes.HANDLE(-1).value):
        err = ctypes.get_last_error()
        if err in (2, 3):
            raise FileNotFoundError(str(path))
        raise OSError(err, f"couldn't open {path.name}")
    fd = msvcrt.open_osfhandle(h, os.O_RDONLY)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def load_closed(account_file, tries=5):
    """Every closed trade of one paper account: the archive's first `archived` lines + the account file's list."""
    for i in range(tries):
        try:
            d = json.loads(read_shared(account_file).decode("utf-8"))
            break
        except FileNotFoundError:
            return None
        except (ValueError, OSError):            # caught mid-save: wait a moment and read again
            if i == tries - 1:
                raise
            time.sleep(0.3)
    closed = list(d.get("closed", []))
    n = int(d.get("archived", 0) or 0)
    if n:
        arch = Path(account_file).with_name(Path(account_file).stem + "_archive.jsonl")
        try:
            lines = read_shared(arch).decode("utf-8").splitlines()[:n]
            closed = [json.loads(x) for x in lines if x.strip()] + closed
        except FileNotFoundError:
            pass
    return closed


def stats(trades):
    wins = sum(1 for t in trades if float(t.get("pnl", 0)) > 0)
    n = len(trades)
    return dict(trades=n, wins=wins, win_rate=round(wins / n * 100, 1) if n else 0.0,
                net_pnl=round(sum(float(t.get("pnl", 0)) for t in trades), 2))


def summarize(paper_dir=None, bots=None):
    """{bot name: {all: stats, coins: {coin: stats}}} for every active bot whose account file exists."""
    out = {}
    for fname, name in (bots if bots is not None else active_bots()):
        closed = load_closed(Path(paper_dir or PAPER) / fname)
        if closed is None:
            continue
        coins = {}
        for t in closed:
            coins.setdefault(t.get("coin") or "BTC", []).append(t)
        out[name] = dict(all=stats(closed), coins={c: stats(v) for c, v in sorted(coins.items())})
    return out


def money(x):
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


HISTORY_DAYS_SHOWN = 60


def with_today(history, summary, now=None):
    """History (date -> {bot: [trades, win_rate, net_pnl]}) with today's numbers in; a later run the same day
    replaces that day's row, so there is one row per day (UTC)."""
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))
    h = {d: dict(v) for d, v in (history or {}).items()}
    h[day] = {name: [s["all"]["trades"], s["all"]["win_rate"], s["all"]["net_pnl"]] for name, s in summary.items()}
    return dict(sorted(h.items()))


def load_history(path=None):
    try:
        return json.loads(Path(path or HISTORY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_history(history, path=None):
    p = Path(path or HISTORY)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(history, indent=1), encoding="utf-8")
    atomic_replace(tmp, p)


def render_history(history):
    if not history:
        return []
    bots = list(dict.fromkeys(b for day in history.values() for b in day))
    md = ["", "## History (one row per day, newest first)", "",
          "Each cell: net P&L since the bot started (closed trades) · trades · win rate.", "",
          "| Day | " + " | ".join(bots) + " |", "|---|" + "---:|" * len(bots)]
    for day in sorted(history, reverse=True)[:HISTORY_DAYS_SHOWN]:
        cells = []
        for b in bots:
            v = history[day].get(b)
            cells.append(f"{money(v[2])} · {v[0]} · {v[1]:.0f}%" if v else "")
        md.append(f"| {day} | " + " | ".join(cells) + " |")
    return md


def render(summary, now=None, history=None):
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() if now is None else now))
    md = [f"# Trading-Bot journal summary", "",
          f"Paper money only. Closed trades per bot, updated {when} by `sync_openindex.py` (read only).", "",
          "| Bot | Trades | Wins | Win rate | Net P&L |", "|---|---:|---:|---:|---:|"]
    for name, s in summary.items():
        a = s["all"]
        md.append(f"| {name} | {a['trades']} | {a['wins']} | {a['win_rate']:.1f}% | {money(a['net_pnl'])} |")
    md += ["", "## By coin", "", "| Bot | Coin | Trades | Wins | Win rate | Net P&L |", "|---|---|---:|---:|---:|---:|"]
    for name, s in summary.items():
        for coin, c in s["coins"].items():
            md.append(f"| {name} | {coin} | {c['trades']} | {c['wins']} | {c['win_rate']:.1f}% | {money(c['net_pnl'])} |")
    md += render_history(history)
    return "\n".join(md) + "\n"


# ---------------------------------------------------------------- OpenIndex (only used without --dry-run)
def token():
    t = os.environ.get("OPENINDEX_WIKI_TOKEN")
    if t:
        return t
    try:
        return json.loads((Path.home() / ".openindex" / "wiki.json").read_text(encoding="utf-8")).get("apiKey")
    except (OSError, ValueError):
        return None


def call(method, path, body=None, tok=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "trading-bot-sync"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def publish(markdown, data):
    tok = token()
    if not tok:
        sys.exit("Not logged in: run  npx @openindex/openindexwiki login  first.")
    st = load_state()
    slug = st.get("slug")
    if slug:                                     # editing is free
        code, r = call("PATCH", f"/api/pages/{slug}", dict(markdown=markdown, json=data, visibility="private"), tok)
        if code == 200:
            return slug, "updated"
        if code != 404:
            sys.exit(f"OpenIndex refused the update ({code}): {r}")
    code, r = call("POST", "/api/pages", dict(title=TITLE, markdown=markdown, json=data, visibility="private"), tok)
    if code not in (200, 201):
        sys.exit(f"OpenIndex refused to create the page ({code}): {r}")
    page = (r or {}).get("page") or r or {}
    if page.get("visibility") != "private":
        sys.exit("Safety stop: OpenIndex didn't confirm the page is private. Check it at openindex.ai.")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")                      # the page id: losing it would mean paying for a new page
    tmp.write_text(json.dumps(dict(st, slug=page["slug"]), indent=2), encoding="utf-8")
    atomic_replace(tmp, STATE)
    return page["slug"], "created (10c)"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print the page; send nothing")
    a = ap.parse_args(argv)
    return run(dry_run=a.dry_run)


def run(dry_run=False, say=print):
    """Work out the scoreboard, add today's row to the history, update the page."""
    summary = summarize()
    history = with_today(load_history(), summary)
    md = render(summary, history=history)
    data = dict(META, bots=summary)
    if dry_run:                                  # nothing is sent and the history file isn't touched
        say(md)
        say(f"Dry run: nothing sent. Would update private page '{load_state().get('slug') or TITLE}' "
            f"({len(md)} characters, {len(summary)} bots, {len(history)} days of history).")
        return 0
    slug, what = publish(md, data)
    save_history(history)                        # only once the page took it
    say(f"Private page {what}: {API}/page/{slug}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
