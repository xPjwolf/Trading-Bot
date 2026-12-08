"""
Back up your data folder (candles, order books, futures data, paper accounts / trade journal).

The code itself is backed up on GitHub; this covers the data, which is too big for GitHub.
Key files (coinalyze_key.txt and anything like it) are NEVER included, so the zip is safe in cloud storage.

Automatic: while terminal.py runs it makes a backup once a day (first check 10 minutes after start) and
copies it to your OneDrive, so it isn't only on this computer. The Data health panel (click the live dot)
shows the last backup and has a "back up now" button.

By hand:  python backup_data.py

Makes:    backups/data-YYYY-MM-DD_HHMM.zip                      (keeps the newest 10 on this PC)
Copies:   OneDrive/Trading-Bot backups/data-YYYY-MM-DD_HHMM.zip  (keeps the newest 7 there)

OneDrive is found by itself once the OneDrive app is signed in on this PC. Until then backups are only
saved on this PC, and the panel says so.
"""
import fnmatch
import json
import os
import shutil
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
OUT = HERE / "backups"
STATUS = DATA / "backup_status.json"
KEEP = 10                          # zips kept on this PC
KEEP_CLOUD = 7                     # zips kept in OneDrive (free OneDrive has 5 GB)
CLOUD_FOLDER = "Trading-Bot backups"
EVERY_S = 24 * 3600                # automatic backup once a day
FIRST_CHECK_S = int(os.environ.get("BACKUP_FIRST", 600))   # first automatic check 10 minutes after the terminal starts
# never put a key or secret in a backup (same patterns .gitignore keeps off GitHub)
NEVER = ["coinalyze_key.txt", "*_key.txt", "*.key", "*.pem", ".env", ".env.*", "secrets*", "api_keys*"]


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


def _prune(folder, keep):
    old = sorted(folder.glob("data-*.zip"))[:-keep] if keep > 0 else []
    for p in old:
        try:
            p.unlink()
        except OSError:
            pass
    return len(old)


def _clear_leftovers(folder, older_than_s=3600):
    """Half-written backups (*.part) left behind when the PC shut down mid-backup. Each can be hundreds of MB and
    nothing else ever removes them. Only ones untouched for an hour (never a backup still being written)."""
    n = 0
    for p in folder.glob("data-*.part"):
        try:
            if time.time() - p.stat().st_mtime > older_than_s:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n


def _free_name(folder, stem):
    """data-YYYY-MM-DD_HHMM.zip, or ..._HHMM_2.zip if two backups land in the same minute (a click on "back up now"
    while the daily one runs, or python backup_data.py next to the terminal) - neither overwrites the other."""
    dest, k = folder / f"{stem}.zip", 2
    while dest.exists():
        dest, k = folder / f"{stem}_{k}.zip", k + 1
    return dest


def _verify(zip_path, expect):
    """Re-read the finished zip: every file's checksum must match and nothing may be missing. A backup that can't be
    restored is worse than none, because it looks fine."""
    with zipfile.ZipFile(zip_path) as z:
        bad = z.testzip()
        if bad:
            raise ValueError(f"backup zip is damaged ({bad} doesn't match its checksum)")
        if len(z.infolist()) != expect:
            raise ValueError(f"backup zip holds {len(z.infolist())} files, expected {expect}")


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
        tmp.replace(status_file)
    except OSError:
        pass


def is_due(now=None, status_file=None, every_s=EVERY_S):
    """True when the last good backup is older than a day (or there's none yet)."""
    st = load_status(status_file)
    last = (st or {}).get("last_ok_at")
    return not last or (now or time.time()) - last / 1000 >= every_s


def make_backup(data=None, out=None, cloud=None, status_file=None, keep=KEEP, keep_cloud=KEEP_CLOUD, say=print):
    """Zip data/ into backups/, copy it to OneDrive, record the result. Returns the status dict.
    cloud: a folder to copy to; None = find OneDrive by itself; False = don't copy."""
    data, out = Path(data or DATA), Path(out or OUT)
    status_file = Path(status_file or STATUS)
    prev = load_status(status_file) or {}
    st = dict(at=int(time.time() * 1000), ok=False, last_ok_at=prev.get("last_ok_at"),
              file=None, mb=None, files=0, skipped=0, cloud=None, cloud_file=None, cloud_error=None, error=None)
    part = None
    try:
        if not data.exists():
            raise FileNotFoundError("no data folder yet - run terminal.py first")
        out.mkdir(parents=True, exist_ok=True)
        _clear_leftovers(out)
        dest = _free_name(out, f"data-{time.strftime('%Y-%m-%d_%H%M')}")
        part = dest.with_name(f"{dest.stem}.{os.getpid()}.part")   # each backup run writes its own part file
        files = [p for p in data.rglob("*") if p.is_file() and not is_secret(p.name)
                 and not p.name.endswith((".tmp", ".part")) and p != status_file]
        say(f"Backing up {len(files)} files ...")
        total = 0
        with zipfile.ZipFile(part, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in files:
                try:
                    z.write(p, Path(data.name) / p.relative_to(data))  # fine while the terminal runs
                    total += p.stat().st_size
                    st["files"] += 1
                except (PermissionError, OSError) as e:
                    st["skipped"] += 1
                    say(f"  skipped {p.name} ({e.__class__.__name__}) - it was being written; next backup gets it")
        _verify(part, st["files"])
        part.replace(dest)
        st.update(ok=True, last_ok_at=st["at"], file=dest.name, mb=round(dest.stat().st_size / 1e6, 1))
        say(f"Saved {dest.name}: {total / 1e6:,.0f} MB of data -> {st['mb']:,.0f} MB zipped")
        n = _prune(out, keep)
        if n:
            say(f"Removed {n} older backup(s) here (keeping the newest {keep}).")

        # copy to OneDrive
        if cloud is not False:
            root = Path(cloud) if cloud else find_onedrive()
            if root is None:
                st["cloud_error"] = "OneDrive not found on this PC"
                say("OneDrive not found (sign in to the OneDrive app to turn on cloud copies). Backup is on this PC only.")
            else:
                try:
                    folder = root / CLOUD_FOLDER
                    folder.mkdir(parents=True, exist_ok=True)
                    _clear_leftovers(folder)
                    tmp = folder / f"{dest.stem}.{os.getpid()}.part"
                    shutil.copyfile(dest, tmp)
                    if tmp.stat().st_size != dest.stat().st_size:
                        raise OSError("the copy came out a different size")
                    tmp.replace(folder / dest.name)
                    st.update(cloud=str(folder), cloud_file=dest.name)
                    say(f"Copied to {folder}")
                    n = _prune(folder, keep_cloud)
                    if n:
                        say(f"Removed {n} older backup(s) from OneDrive (keeping the newest {keep_cloud}).")
                except OSError as e:
                    st["cloud_error"] = f"couldn't copy to OneDrive ({e.__class__.__name__}: {e})"
                    say("Couldn't copy to OneDrive: " + str(e))
    except Exception as e:
        st["error"] = str(e)
        say("Backup failed: " + str(e))
        if part is not None:
            try:
                part.unlink()                             # don't leave a broken half-backup lying around
            except OSError:
                pass
    _save_status(st, status_file)
    return st


def describe(st):
    """One plain line for the console."""
    if not st:
        return "no backup yet"
    if not st.get("ok"):
        return "backup failed: " + (st.get("error") or "unknown")
    where = "copied to OneDrive" if st.get("cloud_file") else f"on this PC only - {st.get('cloud_error') or 'no cloud copy'}"
    return f"backup saved ({st['mb']:,.0f} MB, {where})"


def main():
    st = make_backup()
    if st.get("ok") and not st.get("cloud_file"):
        print("Tip: sign in to the OneDrive app and backups will be copied there automatically.")


if __name__ == "__main__":
    main()
