"""
safe_io.py - small helpers every data collector uses to save files safely.

  atomic_replace(tmp, path)   swap a finished temporary file into place. Anything reading the file at the same
                              moment (the page, the bots, the daily backup) sees the old file or the new one, never
                              half of one. Windows refuses the swap while another program (the backup zipping it,
                              antivirus, OneDrive) has the file open for a moment, so it waits and tries again.
                              The temporary file is flushed to the disk first, so a power cut can't leave an empty
                              or half-written file behind the swap.
  quarantine(path)            a saved file that can't be read (cut short by a crash or power cut) is moved to
                              data/damaged/ instead of stopping the collector, which then downloads/records afresh.
                              Nothing is deleted.
"""
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _to_disk(tmp):
    """Make sure the finished temporary file is really on the disk, not just in Windows' write cache. Otherwise a
    sudden power cut right after the swap can leave the saved file empty or half there."""
    try:
        with open(tmp, "rb+") as f:
            os.fsync(f.fileno())
    except OSError:
        pass                                              # can't (e.g. a read-only share): the swap still happens


def atomic_replace(tmp, path, tries=6):
    tmp, path = Path(tmp), Path(path)
    _to_disk(tmp)
    for i in range(tries):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.2 * (i + 1))                     # 0.2 + 0.4 + ... = up to 3s in total


def quarantine(path, data_dir=None, say=print):
    """Move an unreadable file to data/damaged/<same place> (timestamped, so nothing is overwritten).
    Returns the new path, or None if it couldn't be moved."""
    path = Path(path)
    data_dir = Path(data_dir) if data_dir else HERE / "data"
    try:
        rel = path.resolve().relative_to(data_dir.resolve())
    except ValueError:
        rel = Path(path.name)
    dest = data_dir / "damaged" / rel.parent / f"{path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
    except OSError as e:
        say(f"  couldn't move the damaged file {path.name} aside ({type(e).__name__})")
        return None
    say(f"{time.strftime('%I:%M:%S %p')}  {path.name} couldn't be read (cut short by a crash?) - moved to "
        f"data/damaged/ and starting it again")
    return dest
