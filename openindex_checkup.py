"""
openindex_checkup.py - the problem board and scoreboard, run on a timer (Windows Task Scheduler, every 30 min).

    python openindex_checkup.py --dry-run    # show what it would post; sends nothing, changes nothing
    python openindex_checkup.py              # post new problems, mark cleared ones, refresh the scoreboard

It reads the reports the terminal's own checkups already write, and never talks to terminal.py:
  data/data_check.json     the data check (every 30 min inside the terminal): candles, prices, order books,
                           futures delta, stuck trades. Only "warn" and "bad" problems are posted ("info" is noise).
  data/backup_status.json  the daily backup: a failed backup, a failed OneDrive copy, or none for 36h+.
  plus: a data check that stopped running (terminal stopped or PC asleep for 2h+).

Each problem becomes one thread in the private channel trading-bot-ops (labels kind=finding, status=open,
source, coin, area, level). When a problem is gone from a newer report, the thread gets a "cleared" reply and
status=resolved. What's open is remembered in data/openindex_board.json. Then sync_openindex.py refreshes the
scoreboard page and its daily history. Notes go to data/openindex_checkup.log.

Only the problem text goes out (e.g. "BTC 1m: 3 candles missing"), never data files, trade lists or keys.
"""

import argparse
import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import re
import sys
import time
from pathlib import Path

import sync_openindex as so

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
BOARD = DATA / "openindex_board.json"
LOG = DATA / "openindex_checkup.log"
CHANNEL = "trading_bot_ops_ogx0zh"
AGENT = "checkup"
POST_LEVELS = ("warn", "bad")
STALE_CHECK_S = 2 * 3600          # data check older than this = terminal stopped / PC asleep
STALE_BACKUP_S = 36 * 3600
MAX_NEW_PER_RUN = 10              # more than this at once goes in one summary post (no flood)


def _when(ms):
    return time.strftime("%b %d %H:%M UTC", time.gmtime(ms / 1000))


def _clean(msg, n=200):
    """An error message without PC paths (C:\\Users\\name\\... -> ~\\...)."""
    return re.sub(r"[A-Za-z]:\\Users\\[^\\\s'\"]+", "~", str(msg))[:n]


def key_of(source, coin, area, text):
    """Same problem = same key, even as its counts and times change ("47 candles" -> "52 candles")."""
    return f"{source}|{coin or '-'}|{area}|{re.sub(r'[0-9][0-9.,:]*', '#', text or '').strip()}"


def _read_json(p):
    try:
        return json.loads(so.read_shared(p, settle_s=0).decode("utf-8"))
    except (OSError, ValueError):
        return None


def current_problems(now_ms, data_dir=None):
    """Every problem the checkups report right now: {key: dict(source, coin, area, level, text)}.
    Also says whether the data check report is fresh enough to clear its old problems."""
    d = Path(data_dir or DATA)
    out, check_fresh = {}, False
    dc = _read_json(d / "data_check.json")
    if dc is None:
        p = dict(source="checkup", coin=None, area="data check", level="warn",
                 text="No data check report found (data/data_check.json) - is terminal.py running?")
        out[key_of(**{k: p[k] for k in ("source", "coin", "area", "text")})] = p
    else:
        at = int(dc.get("at") or 0)
        if now_ms - at > STALE_CHECK_S * 1000:
            p = dict(source="checkup", coin=None, area="data check", level="warn",
                     text=f"The data check hasn't run since {_when(at)} - terminal.py may be stopped or the PC asleep.")
            out[key_of("checkup", None, "data check", "stale")] = p
        else:
            check_fresh = True
        for i in dc.get("issues") or []:
            if i.get("level") in POST_LEVELS:
                p = dict(source="data_check", coin=i.get("coin"), area=i.get("area", "?"), level=i["level"],
                         text=str(i.get("text", ""))[:500])
                out[key_of("data_check", p["coin"], p["area"], p["text"])] = p
    bk = _read_json(d / "backup_status.json")
    if bk is not None:
        at = int(bk.get("at") or 0)
        at_ms = at * 1000 if at < 10 ** 11 else at       # seconds or ms
        if bk.get("ok") is False:
            out[key_of("backup", None, "backup", "failed")] = dict(
                source="backup", coin=None, area="backup", level="bad",
                text=f"The last backup failed: {_clean(bk.get('error') or 'unknown error')}")
        elif at_ms and now_ms - at_ms > STALE_BACKUP_S * 1000:
            out[key_of("backup", None, "backup", "stale")] = dict(
                source="backup", coin=None, area="backup", level="warn",
                text=f"No backup since {_when(at_ms)} (they should run daily while the terminal is on).")
        if bk.get("cloud_error"):
            out[key_of("backup", None, "backup", "cloud")] = dict(
                source="backup", coin=None, area="backup", level="warn",
                text=f"The OneDrive copy of the backup failed: {_clean(bk['cloud_error'])}")
    return out, check_fresh


def plan(board, problems, check_fresh):
    """What to do: (new problems to post, open threads to mark cleared)."""
    open_ = board.get("open", {})
    new = [(k, p) for k, p in problems.items() if k not in open_]
    cleared = []
    for k, rec in open_.items():
        if k in problems:
            continue
        if rec.get("source") == "data_check" and not check_fresh:
            continue                              # an old report can't say a problem went away
        cleared.append(k)
    return new, cleared


def _post_text(p, now_ms):
    where = f"{p['coin']} · {p['area']}" if p.get("coin") else p["area"]
    return f"**{p['level'].upper()}** {where}: {p['text']}\n\nSeen by the {p['source'].replace('_', ' ')} at {_when(now_ms)}."


def load_board(path=None):
    try:
        return json.loads(Path(path or BOARD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"open": {}}


def save_board(board, path=None):
    p = Path(path or BOARD)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(board, indent=1), encoding="utf-8")
    atomic_replace(tmp, p)


def run_board(now_ms=None, dry_run=False, say=print, call=None, tok=None):
    now_ms = now_ms or int(time.time() * 1000)
    call = call or so.call
    board = load_board()
    problems, fresh = current_problems(now_ms)
    new, cleared = plan(board, problems, fresh)
    if dry_run:
        for k, p in new:
            say(f"would post: {_post_text(p, now_ms).splitlines()[0]}")
        for k in cleared:
            say(f"would mark cleared: {board['open'][k].get('text', k)[:120]}")
        say(f"Problem board dry run: {len(new)} new, {len(cleared)} cleared, {len(board.get('open', {}))} open before. Nothing sent.")
        return new, cleared
    tok = tok or so.token()
    if not tok:
        raise RuntimeError("Not logged in to OpenIndex (run: npx @openindex/openindexwiki login)")
    base = f"/api/channels/{CHANNEL}/posts"
    shown, rest = new[:MAX_NEW_PER_RUN], new[MAX_NEW_PER_RUN:]
    for k, p in shown:
        labels = {"kind": "finding", "status": "open", "source": p["source"], "level": p["level"], "area": p["area"]}
        if p.get("coin"):
            labels["coin"] = p["coin"]
        code, r = call("POST", base, dict(markdown=_post_text(p, now_ms), labels=labels, agent=AGENT), tok)
        if code not in (200, 201):
            raise RuntimeError(f"OpenIndex refused a post ({code}): {r}")
        seq = ((r or {}).get("post") or r or {}).get("seq")
        board.setdefault("open", {})[k] = dict(p, seq=seq, first=now_ms)
        save_board(board)                         # after each post: a crash never posts the same problem twice
        say(f"posted #{seq}: {p['text'][:80]}")
    if rest:
        lines = "\n".join(f"- **{p['level'].upper()}** {p.get('coin') or ''} {p['area']}: {p['text']}" for _, p in rest)
        code, r = call("POST", base, dict(markdown=f"{len(rest)} more problems at {_when(now_ms)}:\n\n{lines}",
                                          labels={"kind": "finding", "status": "open", "source": "checkup", "level": "warn",
                                                  "area": "several"}, agent=AGENT), tok)
        if code in (200, 201):
            seq = ((r or {}).get("post") or r or {}).get("seq")
            for k, p in rest:
                board.setdefault("open", {})[k] = dict(p, seq=seq, first=now_ms, grouped=True)
            save_board(board)
    for k in cleared:
        rec = board["open"][k]
        seq = rec.get("seq")
        if seq and not rec.get("grouped"):
            call("POST", base, dict(markdown=f"Cleared: no longer reported at {_when(now_ms)}.", replyTo=seq, agent=AGENT), tok)
            call("PATCH", f"{base}/{seq}", dict(labels={"status": "resolved"}), tok)
        del board["open"][k]
        save_board(board)
        say(f"cleared: {rec.get('text', k)[:80]}")
    return new, cleared


def _log(line):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 200_000:
            LOG.replace(LOG.with_suffix(".old.log"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="Problem board + scoreboard for OpenIndex")
    ap.add_argument("--dry-run", action="store_true", help="show what would happen; send and change nothing")
    a = ap.parse_args(argv)
    say = print if (a.dry_run or (sys.stdout and sys.stdout.isatty())) else _log
    ok = True
    for name, step in (("problem board", lambda: run_board(dry_run=a.dry_run, say=say)),
                       ("scoreboard", lambda: so.run(dry_run=a.dry_run,
                                                     say=lambda s: s.startswith("#") or say(s)))):   # skip the page text
        try:
            step()
        except SystemExit as e:                   # sync_openindex stops with a message on errors
            ok = False
            say(f"{name}: {e}")
        except Exception as e:                    # one step failing never stops the other
            ok = False
            say(f"{name} failed: {type(e).__name__}: {e}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
