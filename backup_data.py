"""
Back up your data folder (candles, order books, futures data, paper accounts / trade journal).

The code itself is backed up on GitHub; this covers the data, which is too big for GitHub.
Key files (coinalyze_key.txt and anything like it) are NEVER copied, so the backup is safe in cloud storage.

How it works: a mirror, not a pile of zips.
  OneDrive/Trading-Bot backups/data/      an exact copy of your data/ folder as of the last backup
  OneDrive/Trading-Bot backups/history/   the previous copy of every file that changed or vanished, by day
                                          (kept 7 days, so a file damaged yesterday can still be got back)

Each backup copies ONLY files that are new or changed since the last one. Finished order-book hours never change,
so each is copied once, ever. That keeps the backup about the size of your data folder (plus ~a week of changed
candle/account files), instead of 7 full copies stacking up. Files are copied as they are (already compressed),
so it's quick and barely uses the CPU.

Automatic: while terminal.py runs it backs up once a day (first check 10 minutes after start).
The Data health panel (click the live dot) shows the last backup and has a "back up now" button.
By hand:  python backup_data.py

OneDrive is found by itself once the OneDrive app is signed in on this PC. Without OneDrive the same mirror goes to
backups/ in this folder instead, and the panel says so.

Live folder only: a backup runs only when live_guard.py confirms this copy is the live terminal folder (a valid
LIVE_INSTANCE marker). Anywhere else (a development checkout, a cloud copy, an unmarked folder) it is refused before
OneDrive is looked for and before anything is written - not even backup_status.json - so a copy can never overwrite
the real backup. The terminal's Backup panel then shows the refusal in red; "python backup_data.py" prints it and
exits with code 3.

To restore: copy the folder  OneDrive/Trading-Bot backups/data  back into this folder (with the terminal closed).
For an older copy of one file, look in  history/<date>/ .

Old-style backup zips (data-*.zip) from before this change are left exactly where they are; delete them whenever
you like.
"""
import fnmatch
import json
import os
import shutil
import threading
import time
from pathlib import Path

import live_guard

try:
    from safe_io import atomic_replace
except ImportError:                                   # running from somewhere without safe_io (shouldn't happen)
    def atomic_replace(tmp, path, tries=6):
        Path(tmp).replace(path)

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
OUT = HERE / "backups"                 # used only when OneDrive isn't found
STATUS = DATA / "backup_status.json"
CLOUD_FOLDER = "Trading-Bot backups"
MIRROR = "data"                        # inside the backup folder: the copy of data/
HISTORY = "history"                    # inside the backup folder: previous versions, one folder per day
KEEP_DAYS = 7                          # days of previous versions kept
EVERY_S = 24 * 3600                    # automatic backup once a day
FIRST_CHECK_S = int(os.environ.get("BACKUP_FIRST", 600))   # first automatic check 10 minutes after the terminal starts
FREE_ONEDRIVE_GB = 5.0                 # free OneDrive plan
WARN_AT = 0.8                          # warn when the backup passes 80% of that
EMPTIED = 0.5                          # data/ suddenly missing over half the backed-up files -> don't touch the backup
# never put a key or secret in a backup (same patterns .gitignore keeps off GitHub)
NEVER = ["coinalyze_key.txt", "*_key.txt", "*.key", "*.pem", ".env", ".env.*", "secrets*", "api_keys*"]
_RUN = threading.Lock()                # one backup at a time inside the terminal ("back up now" vs the daily one)
GUARD_OP = "the OneDrive backup"       # how a refusal names this operation


def is_secret(name):
    n = name.lower()
    return any(fnmatch.fnmatch(n, pat) for pat in NEVER)


def find_onedrive():
    """Your OneDrive folder on this PC, or None if the OneDrive app isn't set up.
    (The fake test world points BACKUP_CLOUD_DIR at a sandbox folder so tests never touch the real OneDrive.)"""
    if os.environ.get("BACKUP_CLOUD_DIR"):
        return Path(os.environ["BACKUP_CLOUD_DIR"])
    cands = [os.environ.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    home = Path.home()
    try:
        cands += sorted(str(p) for p in home.glob("OneDrive*") if p.is_dir())
    except OSError:
        pass
    for c in cands:
        if c and Path(c).is_dir():
            return Path(c)
    return None


def load_status(status_file=None):
    try:
        return json.loads(Path(status_file or STATUS).read_text())
    except (OSError, ValueError):
        return None


def _save_status(st, status_file):
    try:
        status_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        atomic_replace(tmp, status_file)
    except OSError:
        pass


def is_due(now=None, status_file=None, every_s=EVERY_S):
    """True when the last good backup is older than a day (or there's none yet)."""
    st = load_status(status_file)
    last = (st or {}).get("last_ok_at")
    return not last or (now or time.time()) - last / 1000 >= every_s


def _wanted(p, status_file):
    return (p.is_file() and not is_secret(p.name) and not p.name.endswith((".tmp", ".part"))
            and p != status_file)


def _same(src_stat, dst):
    """The backed-up copy is current: same size, and modified at the same time (2s slack for odd file systems)."""
    try:
        d = dst.stat()
    except OSError:
        return False
    return d.st_size == src_stat.st_size and abs(d.st_mtime - src_stat.st_mtime) < 2


def _copy(src, dst, src_stat, before_swap=None):
    """Copy one file safely: into a .part file next to it, check it, then swap it in whole (before_swap() runs just
    before, e.g. to keep the old copy). Returns False if the file changed while it was being copied (the next
    backup gets it) - the old backed-up copy then stays as it was."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(f"{dst.name}.{os.getpid()}.part")
    try:
        shutil.copyfile(src, part)
        after = src.stat()
        if (after.st_size != src_stat.st_size or after.st_mtime_ns != src_stat.st_mtime_ns
                or part.stat().st_size != src_stat.st_size):
            part.unlink()
            return False
        os.utime(part, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))   # so the next backup sees it as current
        if before_swap:
            before_swap()
        atomic_replace(part, dst)
        return True
    except BaseException:
        try:
            part.unlink()
        except OSError:
            pass
        raise


def _to_history(f, mirror, hist_day):
    """Move the backed-up copy of a changed/removed file into history/<today>/ (first copy of the day wins)."""
    dest = hist_day / f.relative_to(mirror)
    if dest.exists():                     # today's earlier version is already kept: drop this in-between one
        f.unlink()
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_replace(f, dest)


def _prune_history(hist, keep_days, today):
    """Remove history days older than keep_days. Returns how many day folders went."""
    if not hist.is_dir():
        return 0
    cut = time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(today, "%Y-%m-%d")) - keep_days * 86400))
    n = 0
    for d in hist.iterdir():
        if d.is_dir() and len(d.name) == 10 and d.name < cut:
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n


def _clear_parts(root, older_than_s=3600):
    """Half-copied files (*.part) left behind when the PC shut down mid-backup."""
    for p in root.rglob("*.part"):
        try:
            if time.time() - p.stat().st_mtime > older_than_s:
                p.unlink()
        except OSError:
            pass


def _size(folder):
    total = 0
    for p in folder.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def refused_status(err):
    """The status of a backup the live-folder guard refused at the start. Kept in memory only (never saved: outside
    the live folder nothing is written). refused=True tells it apart from a backup that ran and failed, and from
    one interrupted part-way (interrupted=True, real counts)."""
    return dict(at=int(time.time() * 1000), ok=False, refused=True, identity=err.identity.kind,
                last_ok_at=None, where=None, folder=None, files=0, copied=0, copied_mb=0.0,
                removed=0, skipped=0, mb=None, history_mb=None, cloud=None, cloud_file=None, cloud_error=None,
                space_note=None, error=str(err))


def make_backup(data=None, out=None, cloud=None, status_file=None, keep_days=KEEP_DAYS, say=print, today=None,
                here=None, probe=None):
    """Bring the backup mirror up to date with data/. Returns the status dict.
    cloud: the OneDrive folder to use; None = find OneDrive by itself; False = never use OneDrive (back up to `out`).
    here/probe: passed to live_guard (None = this copy's own folder and the real system; tests pass a synthetic
    folder and probe). Outside the live folder the backup is refused before anything else happens: the returned
    status has refused=True and nothing is looked up or written."""
    with _RUN:
        try:
            live_guard.require_live(GUARD_OP, here, probe)      # FIRST: before OneDrive discovery or any write
        except live_guard.NotLive as e:
            say(str(e))
            return refused_status(e)
        return _make_backup(data, out, cloud, status_file, keep_days, say, today,
                            recheck=lambda: live_guard.require_live(GUARD_OP, here, probe))


def _make_backup(data, out, cloud, status_file, keep_days, say, today, recheck):
    data, out = Path(data or DATA), Path(out or OUT)
    status_file = Path(status_file or STATUS)
    prev = load_status(status_file) or {}
    today = today or time.strftime("%Y-%m-%d")
    st = dict(at=int(time.time() * 1000), ok=False, last_ok_at=prev.get("last_ok_at"), where=None, folder=None,
              files=0, copied=0, copied_mb=0.0, removed=0, skipped=0, mb=None, history_mb=None,
              cloud=None, cloud_file=None, cloud_error=None, space_note=None, error=None)
    try:
        if not data.exists():
            raise FileNotFoundError("no data folder yet - run terminal.py first")
        root = None
        if cloud is not False:
            root = Path(cloud) if cloud else find_onedrive()
            if root is None:
                st["cloud_error"] = "OneDrive not found on this PC"
                say("OneDrive not found (sign in to the OneDrive app to turn on cloud backups). Backing up on this PC.")
            else:
                try:
                    (root / CLOUD_FOLDER).mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    st["cloud_error"] = f"couldn't use OneDrive ({e.__class__.__name__}: {e})"
                    say("Couldn't use OneDrive: " + str(e) + " - backing up on this PC instead.")
                    root = None
        base = (root / CLOUD_FOLDER) if root is not None else out
        st["where"] = "OneDrive" if root is not None else "this PC"
        st["folder"] = str(base)
        mirror, hist = base / MIRROR, base / HISTORY
        mirror.mkdir(parents=True, exist_ok=True)
        _clear_parts(base)

        files = [p for p in data.rglob("*") if _wanted(p, status_file)]
        have = {f.relative_to(mirror) for f in mirror.rglob("*") if f.is_file() and not f.name.endswith(".part")}
        gone = have - {p.relative_to(data) for p in files}
        if have and len(gone) > EMPTIED * len(have):
            raise RuntimeError(f"your data folder is missing {len(gone)} of the {len(have)} backed-up files - "
                               "the backup was left untouched in case something went wrong (restore from it if needed)")
        say(f"Checking {len(files)} files ...")
        hist_day = hist / today
        for p in files:
            rel = p.relative_to(data)
            dst = mirror / rel
            try:
                s = p.stat()
                if _same(s, dst):
                    st["files"] += 1
                    continue
                keep_old = (lambda d=dst: _to_history(d, mirror, hist_day)) if dst.exists() else None
                if _copy(p, dst, s, keep_old):                # previous version kept in history/ for keep_days
                    st["copied"] += 1
                    st["copied_mb"] += s.st_size / 1e6
                    st["files"] += 1
                else:
                    st["skipped"] += 1
            except (PermissionError, OSError) as e:
                st["skipped"] += 1
                say(f"  skipped {rel} ({e.__class__.__name__}) - it was busy; next backup gets it")
        try:
            recheck()                                       # still the live folder? checked again, fresh, before
        except live_guard.NotLive as e:                     # removed files go to history/ and old history is pruned
            # Interrupted, not refused: the copy loop has already run (changed files copied, their previous
            # versions moved to history/). Report that work as it happened, skip removals and pruning, keep the
            # last good backup time, and leave the saved status file exactly as it was.
            st.update(ok=False, interrupted=True, identity=e.identity.kind,
                      copied_mb=round(st["copied_mb"], 1),
                      error=(f"Interrupted: this copy stopped being the live terminal folder during the backup "
                             f"({e.identity.kind}: {'; '.join(e.identity.reasons)}). {st['copied']} new/changed "
                             f"file(s) had already been copied and {st['skipped']} skipped; removing old files and "
                             f"pruning history were skipped."))
            say(st["error"])
            return st                                       # not saved: backup_status.json stays untouched
        for rel in sorted(gone):                            # removed from data/ (e.g. set aside as damaged)
            try:
                _to_history(mirror / rel, mirror, hist_day)
                st["removed"] += 1
            except OSError:
                pass
        for d in sorted((x for x in mirror.rglob("*") if x.is_dir()), key=lambda x: -len(x.parts)):
            try:
                d.rmdir()                                   # tidy empty folders (only works if empty)
            except OSError:
                pass
        _prune_history(hist, keep_days, today)

        mirror_b, hist_b = _size(mirror), _size(hist)
        st["mb"] = round(mirror_b / 1e6, 1)
        st["history_mb"] = round(hist_b / 1e6, 1)
        st["copied_mb"] = round(st["copied_mb"], 1)
        st.update(ok=True, last_ok_at=st["at"])
        if root is not None:
            st.update(cloud=str(base), cloud_file=MIRROR)
            total_gb = (mirror_b + hist_b) / 1e9
            if total_gb >= WARN_AT * FREE_ONEDRIVE_GB:
                st["space_note"] = (f"the backup is {total_gb:.1f} GB - free OneDrive holds {FREE_ONEDRIVE_GB:.0f} GB "
                                    "in total, so check your OneDrive space")
        say(f"Backup up to date in {base}: {st['copied']} new/changed file(s), {st['copied_mb']:,.1f} MB copied; "
            f"{st['mb']:,.0f} MB backed up + {st['history_mb']:,.0f} MB of previous versions")
        if st["space_note"]:
            say("Note: " + st["space_note"])
    except Exception as e:
        st["error"] = str(e)
        say("Backup failed: " + str(e))
    _save_status(st, status_file)
    return st


def describe(st):
    """One plain line for the console."""
    if not st:
        return "no backup yet"
    if st.get("refused"):
        return "backup refused (not the live terminal folder): " + (st.get("error") or "unknown")
    if st.get("interrupted"):
        return "backup interrupted: " + (st.get("error") or "unknown")
    if not st.get("ok"):
        return "backup failed: " + (st.get("error") or "unknown")
    where = "OneDrive" if st.get("cloud_file") else f"this PC only - {st.get('cloud_error') or 'no cloud copy'}"
    line = (f"backup up to date ({where}): {st.get('copied', 0)} new/changed file(s), "
            f"{st.get('copied_mb', 0):,.1f} MB copied, {st.get('mb') or 0:,.0f} MB in total")
    return line + (f" - {st['space_note']}" if st.get("space_note") else "")


def main():
    st = make_backup()
    if st.get("refused"):
        raise SystemExit(live_guard.EXIT_NOT_LIVE)        # 3: refused, nothing was looked up or written
    if st.get("interrupted"):
        print(describe(st))
        raise SystemExit(live_guard.EXIT_NOT_LIVE)        # 3: stopped part-way (counts in the message above)
    if st.get("ok") and not st.get("cloud_file"):
        print("Tip: sign in to the OneDrive app and backups will go there automatically.")


if __name__ == "__main__":
    main()
