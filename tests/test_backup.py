"""Backups: data/ is zipped without any key file, copied to the cloud folder, old copies pruned, and the
'is a backup due?' clock works. Runs in a throwaway folder - never your real data or OneDrive."""
import _setup  # noqa: F401
import os, tempfile, time, zipfile
from pathlib import Path
import backup_data as bk

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

tmp = Path(tempfile.mkdtemp(prefix="bk_test_"))
data, out, cloud, stf = tmp / "data", tmp / "backups", tmp / "OneDrive", tmp / "data" / "backup_status.json"
(data / "orderbook" / "coinbase_BTC-USD").mkdir(parents=True)
(data / "paper").mkdir()
(data / "coinbase_BTC-USD_5m.parquet").write_bytes(os.urandom(5000))
(data / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_20.parquet").write_bytes(os.urandom(3000))
(data / "paper" / "project.json").write_text('{"equity": 10000}')
(data / "half_written.parquet.tmp").write_text("x")
for secret in ("coinalyze_key.txt", "other_key.txt", "Coinalyze_Key.txt", "x.pem", ".env", "secrets.json"):
    (data / secret).write_text("SECRET")          # planted key files that must never be backed up
cloud.mkdir()
quiet = lambda *a: None

check("no backup yet -> one is due", bk.is_due(status_file=stf))
st = bk.make_backup(data, out, cloud, stf, say=quiet)
check("backup succeeds", st["ok"] and not st["error"], st)
zips = sorted(out.glob("data-*.zip"))
check("zip made in backups/", len(zips) == 1)
names = zipfile.ZipFile(zips[0]).namelist()
check("candles, order books and paper accounts are in it",
      {"data/coinbase_BTC-USD_5m.parquet", "data/orderbook/coinbase_BTC-USD/2026-12-06_20.parquet",
       "data/paper/project.json"} <= set(n.replace("\\", "/") for n in names), names)
check("no key or secret file is in it", not any(bk.is_secret(Path(n).name) for n in names)
      and not any("key" in n.lower() or ".env" in n or ".pem" in n or "secret" in n for n in names), names)
check("half-written .tmp files are skipped", not any(n.endswith(".tmp") for n in names))
check("zip isn't left as .part", not list(out.glob("*.part")))
check("copied to the cloud folder", (cloud / bk.CLOUD_FOLDER / zips[0].name).exists() and st["cloud_file"] == zips[0].name)
check("cloud copy is identical", (cloud / bk.CLOUD_FOLDER / zips[0].name).read_bytes() == zips[0].read_bytes())
check("status saved", bk.load_status(stf)["file"] == zips[0].name)
check("just backed up -> not due", not bk.is_due(status_file=stf))
check("a day later -> due", bk.is_due(now=time.time() + 24 * 3600 + 5, status_file=stf))
check("console line mentions OneDrive", "OneDrive" in bk.describe(st), bk.describe(st))

# pruning: keep the newest N on the PC and in the cloud
for i in range(12):
    for f in (out / f"data-2020-01-{i + 1:02d}_0000.zip", cloud / bk.CLOUD_FOLDER / f"data-2020-01-{i + 1:02d}_0000.zip"):
        f.write_bytes(b"old")
st = bk.make_backup(data, out, cloud, stf, keep=10, keep_cloud=7, say=quiet)
check("keeps the newest 10 on this PC", len(list(out.glob("data-*.zip"))) == 10)
cl = sorted((cloud / bk.CLOUD_FOLDER).glob("data-*.zip"))
check("keeps the newest 7 in the cloud, newest included", len(cl) == 7 and cl[-1].name == st["file"], [p.name for p in cl])

# no OneDrive: still backs up on this PC and says so
(tmp / "a_file").write_text("not a folder")
st = bk.make_backup(data, out, tmp / "a_file", stf, say=quiet)
check("can't copy to the cloud -> PC backup still ok, error shown", st["ok"] and not st["cloud_file"] and "couldn't copy" in st["cloud_error"], st)
os.environ["BACKUP_CLOUD_DIR"] = ""
real = bk.find_onedrive
bk.find_onedrive = lambda: None
st = bk.make_backup(data, out, None, stf, say=quiet)
bk.find_onedrive = real
check("OneDrive not found -> saved on this PC only", st["ok"] and not st["cloud_file"] and "OneDrive not found" in st["cloud_error"], st)
check("console line says PC only", "this PC only" in bk.describe(st), bk.describe(st))

# fake-world safety switch points at a sandbox folder
os.environ["BACKUP_CLOUD_DIR"] = str(tmp / "fake_cloud")
check("BACKUP_CLOUD_DIR overrides OneDrive (tests never touch the real one)", bk.find_onedrive() == tmp / "fake_cloud")
del os.environ["BACKUP_CLOUD_DIR"]

# missing data folder: fails cleanly, last good backup remembered
last_ok = bk.load_status(stf)["last_ok_at"]
st = bk.make_backup(tmp / "no_data", out, cloud, stf, say=quiet)
check("no data folder -> clear failure", not st["ok"] and "no data folder" in st["error"], st)
check("failure keeps the last good backup time", st["last_ok_at"] == last_ok)

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
