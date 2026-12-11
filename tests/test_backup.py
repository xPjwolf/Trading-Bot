"""Backups (a mirror of data/, only new or changed files copied): no key file is ever copied, unchanged files aren't
copied again, changed/removed files keep their previous version in history/ for 7 days, old history is pruned, an
emptied data folder never wipes the backup, and the 'is a backup due?' clock works.
Live folder only (Phase 7 B2a): outside a verified live folder (DEV, UNKNOWN) the backup is refused before OneDrive
is looked for and before anything is written, from the command line and from the terminal's backup worker alike.
The permitted case uses a synthetic live folder (fake machine/drive probe, tests/_setup.py).
Runs in a throwaway folder - never your real data or OneDrive."""
import _setup  # noqa: F401
import os, tempfile, threading, time
from pathlib import Path
import backup_data as bk
import live_guard as lg

LIVE = _setup.synthetic_live_folder()                 # a throwaway folder live_guard accepts as LIVE (fake probe)
def mk(*a, **k):
    """make_backup as the live folder would run it (synthetic LIVE identity)."""
    return bk.make_backup(*a, here=LIVE, probe=_setup.FakeProbe.make(), **k)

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
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-09")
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
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-10")
check("nothing changed -> nothing copied", st["ok"] and st["copied"] == 0 and st["files"] == 3, st)
old_candle = candle.read_bytes()
candle.write_bytes(os.urandom(5200))
os.utime(candle, (time.time() + 10, time.time() + 10))
hour2 = data / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_21.parquet"
hour2.write_bytes(os.urandom(3000))
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-10")
check("only the new hour and the changed candle file are copied", st["copied"] == 2 and st["files"] == 4, st)
check("the mirror has the new versions", (mirror / "coinbase_BTC-USD_5m.parquet").read_bytes() == candle.read_bytes()
      and (mirror / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_21.parquet").exists())
check("the previous candle file is kept in history/<day>/", (hist / "2026-12-10" / "coinbase_BTC-USD_5m.parquet").read_bytes() == old_candle)
check("finished order-book hours never go to history (copied once)", not (hist / "2026-12-10" / "orderbook").exists())

# a file removed from data/ (e.g. moved aside as damaged) goes to history, not lost at once
acct2 = data / "paper" / "vwap.json"; acct2.write_text("{}")
mk(data, out, cloud, stf, say=quiet, today="2026-12-11")
acct2.unlink()
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-12")
check("removed file leaves the mirror but is kept in history", st["removed"] == 1 and not (mirror / "paper" / "vwap.json").exists()
      and (hist / "2026-12-12" / "paper" / "vwap.json").exists(), st)

# history older than 7 days is pruned
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-18")
check("history from 8 days ago pruned, last 7 days kept", not (hist / "2026-12-10").exists() and (hist / "2026-12-12").exists(),
      sorted(p.name for p in hist.iterdir()))

# a file that changes while being copied is skipped, and the old copy stays
real_copy = bk.shutil.copyfile
def busy_copy(src, dst):
    real_copy(src, dst); os.utime(src, (time.time() + 99, time.time() + 99))   # the terminal saved it mid-copy
bk.shutil.copyfile = busy_copy
before = (mirror / "paper" / "project.json").read_text()
acct.write_text('{"equity": 10500}'); os.utime(acct, (time.time() + 50, time.time() + 50))
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-18")
bk.shutil.copyfile = real_copy
check("file changing mid-copy -> skipped, old copy kept, no .part left", st["ok"] and st["skipped"] == 1
      and (mirror / "paper" / "project.json").read_text() == before and not list(base.rglob("*.part")), st)
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-18")
check("...and the next backup copies it", st["copied"] == 1 and (mirror / "paper" / "project.json").read_text() == acct.read_text(), st)

# an emptied data folder must not wipe the backup
saved = {p: p.read_bytes() for p in data.rglob("*") if p.is_file()}
for p in list(saved):
    if p.suffix == ".parquet":
        p.unlink()
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-19")
check("data folder suddenly mostly empty -> backup refuses and leaves the mirror alone",
      not st["ok"] and "missing" in st["error"] and (mirror / "coinbase_BTC-USD_5m.parquet").exists(), st)
for p, b in saved.items():
    p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b)

# no OneDrive / OneDrive unusable: the same mirror goes to backups/ on this PC
(tmp / "a_file").write_text("not a folder")
st = mk(data, out, tmp / "a_file", stf, say=quiet, today="2026-12-19")
check("can't use OneDrive -> backed up on this PC, reason shown", st["ok"] and not st["cloud_file"]
      and "couldn't use OneDrive" in st["cloud_error"] and (out / bk.MIRROR / "paper" / "project.json").exists(), st)
real = bk.find_onedrive
bk.find_onedrive = lambda: None
st = mk(data, out, None, stf, say=quiet, today="2026-12-19")
bk.find_onedrive = real
check("OneDrive not found -> this PC only", st["ok"] and not st["cloud_file"] and "OneDrive not found" in st["cloud_error"]
      and st["where"] == "this PC", st)
check("console line says PC only", "this PC only" in bk.describe(st), bk.describe(st))

# space warning near the free OneDrive limit
real_free = bk.FREE_ONEDRIVE_GB
bk.FREE_ONEDRIVE_GB = 0.00001
st = mk(data, out, cloud, stf, say=quiet, today="2026-12-19")
bk.FREE_ONEDRIVE_GB = real_free
check("warns when the backup nears the free OneDrive space", st["ok"] and "OneDrive" in (st["space_note"] or ""), st)

# fake-world safety switch points at a sandbox folder
os.environ["BACKUP_CLOUD_DIR"] = str(tmp / "fake_cloud")
check("BACKUP_CLOUD_DIR overrides OneDrive (tests never touch the real one)", bk.find_onedrive() == tmp / "fake_cloud")
del os.environ["BACKUP_CLOUD_DIR"]

# missing data folder: fails cleanly, last good backup remembered
last_ok = bk.load_status(stf)["last_ok_at"]
st = mk(tmp / "no_data", out, cloud, stf, say=quiet)
check("no data folder -> clear failure", not st["ok"] and "no data folder" in st["error"], st)
check("failure keeps the last good backup time", st["last_ok_at"] == last_ok)

# speed: an up-to-date backup of ~1,500 files (your real data's size) is just a quick check
big = tmp / "big"; (big / "orderbook").mkdir(parents=True)
for i in range(1500):
    (big / "orderbook" / f"h{i}.parquet").write_bytes(b"x" * 100)
mk(big, out, tmp / "bigcloud", tmp / "bigstatus.json", say=quiet)
t = time.time()
st = mk(big, out, tmp / "bigcloud", tmp / "bigstatus.json", say=quiet)
check("re-checking 1,500 unchanged files takes under 3s and copies nothing", st["copied"] == 0 and time.time() - t < 3,
      f"{time.time() - t:.2f}s")

# ---------- Phase 7 B2a: a backup runs only in the live folder ----------
def tree(root):
    """Every file and folder under root, to prove a refused backup wrote nothing."""
    return sorted(str(q) for q in Path(root).rglob("*"))

class Sentinel:
    """Stands in for OneDrive discovery and file copying: counts calls and fails loudly if reached."""
    def __init__(self): self.calls = 0
    def __call__(self, *a, **k):
        self.calls += 1
        raise AssertionError("reached past the live-folder guard")

def with_sentinels(fn):
    find, copy = Sentinel(), Sentinel()
    real_find, real_copy = bk.find_onedrive, bk.shutil.copyfile
    bk.find_onedrive, bk.shutil.copyfile = find, copy
    try:
        return fn(), find.calls + copy.calls
    finally:
        bk.find_onedrive, bk.shutil.copyfile = real_find, real_copy

def refused_case(name, here, probe, want_kind):
    g = tmp / f"guard_{name}"; gd = g / "data"; (gd / "paper").mkdir(parents=True)
    (gd / "paper" / "a.json").write_text("{}")
    before = tree(g)
    for cl, how in ((None, "OneDrive looked up by itself"), (g / "cloud", "an explicit cloud folder")):
        said = []
        st, reached = with_sentinels(lambda: bk.make_backup(gd, g / "backups", cl, gd / "backup_status.json",
                                                            say=said.append, here=here, probe=probe))
        check(f"{name} ({how}): backup refused, identity {want_kind}", st["refused"] and not st["ok"]
              and st["identity"] == want_kind and st["error"].startswith("Refused:"), st)
        check(f"{name} ({how}): OneDrive never looked up, nothing copied", reached == 0)
        check(f"{name} ({how}): nothing written (no status file, no backups/ or cloud folder)", tree(g) == before,
              sorted(set(tree(g)) - set(before)))
        check(f"{name} ({how}): the refusal is said once, in plain words", len(said) == 1 and "live terminal folder" in said[0], said)
        check(f"{name} ({how}): console line says refused", bk.describe(st).startswith("backup refused"), bk.describe(st))

dev = tmp / "dev_copy"; (dev / ".git").mkdir(parents=True)                      # a Git checkout = DEV
refused_case("DEV checkout", dev, _setup.FakeProbe.make(), lg.DEV)
plain = tmp / "plain_copy"; plain.mkdir()                                        # no marker, no Git = UNKNOWN
refused_case("unmarked folder", plain, _setup.FakeProbe.make(), lg.UNKNOWN)
refused_case(f"live folder with {lg.FORCE_OFF} set", LIVE, _setup.FakeProbe.make({lg.FORCE_OFF: ""}), lg.UNKNOWN)
check("the synthetic live folder itself is permitted (control)", lg.identity(LIVE, _setup.FakeProbe.make()).live)

# the defaults (what the command line and the terminal use): this checkout is a Git checkout, so DEV
real_paths = bk.DATA, bk.OUT, bk.STATUS
gd = tmp / "guard_default"; bk.DATA, bk.OUT, bk.STATUS = gd / "data", gd / "backups", gd / "data" / "backup_status.json"
(gd / "data").mkdir(parents=True); (gd / "data" / "x.json").write_text("{}")
before = tree(gd)
st, reached = with_sentinels(lambda: bk.make_backup(say=quiet))
check("default call in this checkout: refused as DEV, nothing looked up or written",
      st["refused"] and st["identity"] == lg.DEV and reached == 0 and tree(gd) == before, st)

# command line: python backup_data.py -> refused, exit code 3, nothing looked up or written
code = None
def run_cli():
    global code
    try:
        bk.main()
    except SystemExit as e:
        code = e.code
_, reached = with_sentinels(run_cli)
check("command line: refused with exit code 3, OneDrive never looked up, nothing written",
      code == lg.EXIT_NOT_LIVE == 3 and reached == 0 and tree(gd) == before, code)

# the terminal's backup worker ("back up now" from the page) goes through the same guard
import terminal as T                                                             # noqa: E402
find, copy = Sentinel(), Sentinel()
real_find, real_copy = bk.find_onedrive, bk.shutil.copyfile
bk.find_onedrive, bk.shutil.copyfile = find, copy
T.BACKUP.update(status=None, running=False, asked=time.time())
threading.Thread(target=T.backup_worker, daemon=True).start()
deadline = time.time() + 30
while time.time() < deadline and not (T.BACKUP["status"] or {}).get("at"):
    time.sleep(0.2)
time.sleep(0.5)
ws = T.BACKUP["status"] or {}
bk.find_onedrive, bk.shutil.copyfile = real_find, real_copy
check("terminal worker: the backup is refused as DEV", ws.get("refused") and ws.get("identity") == lg.DEV and not ws.get("ok"), ws)
check("terminal worker: OneDrive never looked up, nothing copied, nothing written",
      find.calls == 0 and copy.calls == 0 and tree(gd) == before)
check("terminal worker: the Backup panel gets ok=false and a plain 'Refused: ...' reason",
      ws.get("ok") is False and (ws.get("error") or "").startswith("Refused: the OneDrive backup only runs in the live terminal folder"),
      ws.get("error"))
check("terminal worker: not left 'running'", T.BACKUP["running"] is False)
bk.DATA, bk.OUT, bk.STATUS = real_paths

# synthetic LIVE: OneDrive discovery is reached (all the mirror scenarios above ran as LIVE too)
gl = tmp / "guard_live"; (gl / "data").mkdir(parents=True); (gl / "data" / "a.json").write_text("{}")
seen = []
real_find = bk.find_onedrive
bk.find_onedrive = lambda: seen.append(1) or (gl / "cloud")
st = mk(gl / "data", gl / "backups", None, gl / "data" / "backup_status.json", say=quiet)
bk.find_onedrive = real_find
check("synthetic LIVE: OneDrive is looked up and the mirror is written",
      st["ok"] and not st.get("refused") and seen == [1] and (gl / "cloud" / bk.CLOUD_FOLDER / bk.MIRROR / "a.json").exists(), st)

# re-checked before anything is moved to history/ or pruned: a folder that stops being live mid-backup is reported
# as INTERRUPTED (the copy loop already ran), with the real counts; removals and pruning are skipped, nothing saved
gr = tmp / "guard_recheck"; (gr / "data").mkdir(parents=True)
(gr / "data" / "a.json").write_text('{"v": 1}'); (gr / "data" / "b.json").write_text("{}")
gstf = gr / "data" / "backup_status.json"
first = mk(gr / "data", gr / "backups", gr / "cloud", gstf, say=quiet, today="2026-12-20")
gmir, ghist = gr / "cloud" / bk.CLOUD_FOLDER / bk.MIRROR, gr / "cloud" / bk.CLOUD_FOLDER / bk.HISTORY
old_day = ghist / "2026-12-01"; old_day.mkdir(parents=True); (old_day / "old.json").write_text("{}")  # due for pruning
(gr / "data" / "a.json").write_text('{"v": 2, "changed": true}')               # one changed file
os.utime(gr / "data" / "a.json", (time.time() + 20, time.time() + 20))
(gr / "data" / "b.json").unlink()                                              # one removed file
status_before = gstf.read_bytes()
flip = _setup.FakeProbe.make()
real_mid = flip.machine_id
def mid_then_off():
    flip.env[lg.FORCE_OFF] = ""                       # LIVE for the startup check, switched off for the re-check
    return real_mid()
flip.machine_id = mid_then_off
said = []
st = bk.make_backup(gr / "data", gr / "backups", gr / "cloud", gstf, say=said.append, today="2026-12-21",
                    here=LIVE, probe=flip)
check("re-check fails -> reported as interrupted, not as refused at startup",
      st.get("interrupted") and not st.get("refused") and st["ok"] is False and st["identity"] == lg.UNKNOWN, st)
check("interrupted: the changed file was copied and counted", st["copied"] == 1 and st["skipped"] == 0
      and (gmir / "a.json").read_text() == (gr / "data" / "a.json").read_text(), st)
check("interrupted: its previous version went to history/ as usual", (ghist / "2026-12-21" / "a.json").read_text() == '{"v": 1}')
check("interrupted: the removed file stays in the mirror (removal skipped)", (gmir / "b.json").exists()
      and not (ghist / "2026-12-21" / "b.json").exists() and st["removed"] == 0, st)
check("interrupted: history pruning skipped (8+ day old history still there)", (old_day / "old.json").exists())
check("interrupted: last good backup time kept", st["last_ok_at"] == first["last_ok_at"] and first["ok"], st)
check("interrupted: the saved status file is untouched", gstf.read_bytes() == status_before)
check("interrupted: the message (console and Backup panel) says interrupted, with the counts",
      st["error"].startswith("Interrupted:") and "1 new/changed file(s) had already been copied and 0 skipped" in st["error"]
      and said and said[-1] == st["error"], st["error"])
check("interrupted: console line", bk.describe(st).startswith("backup interrupted: Interrupted:"), bk.describe(st))
real_mb = bk.make_backup
bk.make_backup = lambda *a, **k: dict(st)                                       # the CLI shows it and exits 3
code = None
try:
    bk.main()
except SystemExit as e:
    code = e.code
bk.make_backup = real_mb
check("interrupted: command line exits with code 3", code == lg.EXIT_NOT_LIVE, code)

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
