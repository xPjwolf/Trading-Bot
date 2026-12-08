"""
Back up your data folder (candles, order books, futures data, paper accounts / trade journal).

The code itself is backed up on GitHub; this covers the data, which is too big for GitHub.
Your Coinalyze key is NOT included, so the zip is safe to upload to cloud storage.

Run:  python backup_data.py
Makes:  backups/data-YYYY-MM-DD_HHMM.zip   (keeps the newest 10, deletes older ones)
"""
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
OUT = HERE / "backups"
KEEP = 10
NEVER = {"coinalyze_key.txt"}            # never put the key in a backup


def main():
    if not DATA.exists():
        print("No data folder yet - run terminal.py first.")
        return
    OUT.mkdir(exist_ok=True)
    dest = OUT / f"data-{time.strftime('%Y-%m-%d_%H%M')}.zip"
    files = [p for p in DATA.rglob("*") if p.is_file() and p.name not in NEVER and not p.name.endswith(".tmp")]
    total = 0
    print(f"Backing up {len(files)} files ...")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in files:
            try:
                z.write(p, p.relative_to(HERE))   # works while the terminal is running (it only adds files)
                total += p.stat().st_size
            except (PermissionError, OSError) as e:
                print(f"  skipped {p.name} ({e.__class__.__name__}) - it was being written; next backup gets it")
    print(f"Saved {dest.name}: {total / 1e6:,.0f} MB of data -> {dest.stat().st_size / 1e6:,.0f} MB zipped")
    old = sorted(OUT.glob("data-*.zip"))[:-KEEP]
    for p in old:
        p.unlink()
    if old:
        print(f"Removed {len(old)} older backup(s) (keeping the newest {KEEP}).")
    print("Tip: copy the newest zip to OneDrive / Google Drive / a USB stick so it isn't only on this computer.")


if __name__ == "__main__":
    main()
