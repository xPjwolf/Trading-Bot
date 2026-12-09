"""Backups (a mirror of data/, only new or changed files copied): no key file is ever copied, unchanged files aren't
copied again, changed/removed files keep their previous version in history/ for 7 days, old history is pruned, an
emptied data folder never wipes the backup, and the 'is a backup due?' clock works.
Runs in a throwaway folder - never your real data or OneDrive."""
import _setup  # noqa: F401
import os, tempfile, time
from pathlib import Path
import backup_data as bk

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

tmp = Path(tempfile.mkdtemp(prefix="bk_test_"))
data, out, cloud, stf = tmp / "data", tmp / "backups", tmp / "OneDrive", tmp / "data" / "backup_status.json"
(data / "orderbook" / "coinbase_BTC-USD").mkdir(parents=True)
(data / "paper").mkdir()
candle = data / "coinbase_BTC-USD_5m.parquet"
hour1 = data / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_20.parquet"
acct = data / "paper" / "project.json"
candle.write_bytes(os.urandom(5000))
hour1.write_bytes(os.urandom(3000))
acct.write_text('{"equity": 10000}')
(data / "half_written.parquet.tmp").write_text("x")
for secret in ("coinalyze_key.txt", "other_key.txt", "Coinalyze_Key.txt", "x.pem", ".env", "secrets.json"):
    (data / secret).write_text("SECRET")          # planted key files that must never be backed up
(data / "paper" / "api_keys.json").write_text("SECRET")
cloud.mkdir()
old_zip = cloud / bk.CLOUD_FOLDER / "data-2026-12-08_0222.zip"   # an old-style backup must be left alone
old_zip.parent.mkdir()
old_zip.write_bytes(b"old zip")
quiet = lambda *a: None
base = cloud / bk.CLOUD_FOLDER
mirror, hist = base / bk.MIRROR, base / bk.HISTORY
def backed_up():
    return sorted(str(p.relative_to(mirror)).replace("\\", "/") for p in mirror.rglob("*") if p.is_file())

check("no backup yet -> one is due", bk.is_due(status_file=stf))
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-09")
check("first backup succeeds", st["ok"] and not st["error"], st)
check("everything copied the first time", st["copied"] == 3 and st["files"] == 3, st)
names = backed_up()
check("candles, order books and paper accounts are in the mirror",
      names == ["coinbase_BTC-USD_5m.parquet", "orderbook/coinbase_BTC-USD/2026-12-06_20.parquet", "paper/project.json"], names)
check("copies are identical", (mirror / "coinbase_BTC-USD_5m.parquet").read_bytes() == candle.read_bytes()
      and (mirror / "paper" / "project.json").read_text() == acct.read_text())
everything = [str(p.relative_to(base)) for p in base.rglob("*")]
check("no key or secret file anywhere in the backup", not any("key" in n.lower() or ".env" in n or ".pem" in n or "secret" in n.lower()
                                                            for n in everything), everything)
check("half-written .tmp files and the status file aren't copied", not any(n.endswith((".tmp", "backup_status.json")) for n in everything))
check("no .part files left behind", not list(base.rglob("*.part")))
check("old-style zip left exactly as it was", old_zip.read_bytes() == b"old zip")
check("status says OneDrive", st["cloud_file"] and st["where"] == "OneDrive" and "OneDrive" in bk.describe(st), bk.describe(st))
check("just backed up -> not due", not bk.is_due(status_file=stf))
check("a day later -> due", bk.is_due(now=time.time() + 24 * 3600 + 5, status_file=stf))

# second day: nothing changed, then only the candle file changes and a new order-book hour appears
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-10")
check("nothing changed -> nothing copied", st["ok"] and st["copied"] == 0 and st["files"] == 3, st)
old_candle = candle.read_bytes()
candle.write_bytes(os.urandom(5200))
os.utime(candle, (time.time() + 10, time.time() + 10))
hour2 = data / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_21.parquet"
hour2.write_bytes(os.urandom(3000))
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-10")
check("only the new hour and the changed candle file are copied", st["copied"] == 2 and st["files"] == 4, st)
check("the mirror has the new versions", (mirror / "coinbase_BTC-USD_5m.parquet").read_bytes() == candle.read_bytes()
      and (mirror / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_21.parquet").exists())
check("the previous candle file is kept in history/<day>/", (hist / "2026-12-10" / "coinbase_BTC-USD_5m.parquet").read_bytes() == old_candle)
check("finished order-book hours never go to history (copied once)", not (hist / "2026-12-10" / "orderbook").exists())

# a file removed from data/ (e.g. moved aside as damaged) goes to history, not lost at once
acct2 = data / "paper" / "vwap.json"; acct2.write_text("{}")
bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-11")
acct2.unlink()
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-12")
check("removed file leaves the mirror but is kept in history", st["removed"] == 1 and not (mirror / "paper" / "vwap.json").exists()
      and (hist / "2026-12-12" / "paper" / "vwap.json").exists(), st)

# history older than 7 days is pruned
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-18")
check("history from 8 days ago pruned, last 7 days kept", not (hist / "2026-12-10").exists() and (hist / "2026-12-12").exists(),
      sorted(p.name for p in hist.iterdir()))

# a file that changes while being copied is skipped, and the old copy stays
real_copy = bk.shutil.copyfile
def busy_copy(src, dst):
    real_copy(src, dst); os.utime(src, (time.time() + 99, time.time() + 99))   # the terminal saved it mid-copy
bk.shutil.copyfile = busy_copy
before = (mirror / "paper" / "project.json").read_text()
acct.write_text('{"equity": 10500}'); os.utime(acct, (time.time() + 50, time.time() + 50))
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-18")
bk.shutil.copyfile = real_copy
check("file changing mid-copy -> skipped, old copy kept, no .part left", st["ok"] and st["skipped"] == 1
      and (mirror / "paper" / "project.json").read_text() == before and not list(base.rglob("*.part")), st)
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-18")
check("...and the next backup copies it", st["copied"] == 1 and (mirror / "paper" / "project.json").read_text() == acct.read_text(), st)

# an emptied data folder must not wipe the backup
saved = {p: p.read_bytes() for p in data.rglob("*") if p.is_file()}
for p in list(saved):
    if p.suffix == ".parquet":
        p.unlink()
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-19")
check("data folder suddenly mostly empty -> backup refuses and leaves the mirror alone",
      not st["ok"] and "missing" in st["error"] and (mirror / "coinbase_BTC-USD_5m.parquet").exists(), st)
for p, b in saved.items():
    p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b)

# no OneDrive / OneDrive unusable: the same mirror goes to backups/ on this PC
(tmp / "a_file").write_text("not a folder")
st = bk.make_backup(data, out, tmp / "a_file", stf, say=quiet, today="2026-12-19")
check("can't use OneDrive -> backed up on this PC, reason shown", st["ok"] and not st["cloud_file"]
      and "couldn't use OneDrive" in st["cloud_error"] and (out / bk.MIRROR / "paper" / "project.json").exists(), st)
real = bk.find_onedrive
bk.find_onedrive = lambda: None
st = bk.make_backup(data, out, None, stf, say=quiet, today="2026-12-19")
bk.find_onedrive = real
check("OneDrive not found -> this PC only", st["ok"] and not st["cloud_file"] and "OneDrive not found" in st["cloud_error"]
      and st["where"] == "this PC", st)
check("console line says PC only", "this PC only" in bk.describe(st), bk.describe(st))

# space warning near the free OneDrive limit
real_free = bk.FREE_ONEDRIVE_GB
bk.FREE_ONEDRIVE_GB = 0.00001
st = bk.make_backup(data, out, cloud, stf, say=quiet, today="2026-12-19")
bk.FREE_ONEDRIVE_GB = real_free
check("warns when the backup nears the free OneDrive space", st["ok"] and "OneDrive" in (st["space_note"] or ""), st)

# fake-world safety switch points at a sandbox folder
os.environ["BACKUP_CLOUD_DIR"] = str(tmp / "fake_cloud")
check("BACKUP_CLOUD_DIR overrides OneDrive (tests never touch the real one)", bk.find_onedrive() == tmp / "fake_cloud")
del os.environ["BACKUP_CLOUD_DIR"]

# missing data folder: fails cleanly, last good backup remembered
last_ok = bk.load_status(stf)["last_ok_at"]
st = bk.make_backup(tmp / "no_data", out, cloud, stf, say=quiet)
check("no data folder -> clear failure", not st["ok"] and "no data folder" in st["error"], st)
check("failure keeps the last good backup time", st["last_ok_at"] == last_ok)

# speed: an up-to-date backup of ~1,500 files (your real data's size) is just a quick check
big = tmp / "big"; (big / "orderbook").mkdir(parents=True)
for i in range(1500):
    (big / "orderbook" / f"h{i}.parquet").write_bytes(b"x" * 100)
bk.make_backup(big, out, tmp / "bigcloud", tmp / "bigstatus.json", say=quiet)
t = time.time()
st = bk.make_backup(big, out, tmp / "bigcloud", tmp / "bigstatus.json", say=quiet)
check("re-checking 1,500 unchanged files takes under 3s and copies nothing", st["copied"] == 0 and time.time() - t < 3,
      f"{time.time() - t:.2f}s")

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
