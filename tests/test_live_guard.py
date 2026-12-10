"""live_guard.py: who counts as the LIVE terminal folder. Synthetic only: every check runs in throwaway temp folders
with a fake machine identifier, fake drives and fake OneDrive folders (the Fake probe below). It never reads the real
machine identifier, a real marker, credentials or trading data, and it never creates a marker outside its own temp
folder. Cases the operating system can't set up here (for example a symlink without permission) are printed as
SKIP lines, never counted as passes."""
import ast, io, json, os, shutil, subprocess, sys, tempfile, threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import live_guard as lg  # noqa: E402

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)
def skip(n, why): print(f"SKIP {n} ({why})")
def quiet(*a, **k): pass

MACHINE = "00000000-1111-2222-3333-synthetic000"
NOW = "2026-12-10T00:00:00Z"


class Fake(lg.SystemProbe):
    """Real file system for links/stat in the temp folder; everything machine-specific is synthetic."""
    def __init__(self, machine=MACHINE, platform="win32", env=None, drive=None, onedrive=(), invoked=()):
        super().__init__()
        self.platform, self.env, self._machine = platform, dict(env or {}), machine
        self._drive = dict(drive or {"type": "fixed", "subst": False, "known": True, "fs": "NTFS"})
        self._onedrive, self._invoked, self.machine_calls = list(onedrive), list(invoked), 0
    def machine_id(self):
        self.machine_calls += 1
        if isinstance(self._machine, Exception):
            raise self._machine
        return self._machine
    def drive_info(self, p): return dict(self._drive)
    def onedrive_dirs(self): return list(self._onedrive)
    def invoked_paths(self): return list(self._invoked)
    def longpath(self, p): return str(p)


BASE = Path(os.path.realpath(tempfile.mkdtemp(prefix="live_guard_test_")))   # realpath: no 8.3 short names
SEEN = []                                                                     # every reason produced (leak check)

def ident(d, probe=None):
    i = lg.identity(d, probe or Fake())
    SEEN.extend(i.reasons)
    return i

def kind(d, probe=None): return ident(d, probe).kind
def why(d, probe=None): return "; ".join(ident(d, probe).reasons)

def folder(name):
    d = BASE / name
    d.mkdir(parents=True)
    return d

def live_folder(name, probe=None):
    d = folder(name)
    rc = lg.create_marker(d, probe=probe or Fake(), confirm=lambda: True, say=quiet, now_utc=NOW)
    assert rc == 0, f"setup: marker creation failed in {name}"
    return d

def make_link(link, target):
    """A symlink (or, on Windows, a junction if symlinks aren't allowed). None if neither can be made."""
    try:
        os.symlink(str(target), str(link), target_is_directory=Path(target).is_dir())
        return "symlink"
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32" and Path(target).is_dir():
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if r.returncode == 0:
            return "junction"
    return None


# ---------------------------------------------------------------- 1. creating the marker (synthetic folders only)
d1 = folder("create")
rc = lg.create_marker(d1, probe=Fake(), confirm=lambda: True, say=quiet, now_utc=NOW)
check("owner marker creation works in a plain synthetic folder", rc == 0 and kind(d1) == lg.LIVE, why(d1))
check("require_live passes there and returns the identity", lg.require_live("test op", d1, Fake()).live)
raw = (d1 / lg.MARKER).read_bytes()
fields = json.loads(raw)
check("marker holds exactly the five expected fields", set(fields) == set(lg.FIELDS) and fields["schema"] == lg.SCHEMA)
text = raw.decode()
check("marker holds no path and no machine identifier in clear text",
      str(d1) not in text and os.path.normcase(str(d1)) not in text and MACHINE not in text and MACHINE.lower() not in text)
check("marker is LF text ending in a newline", text.endswith("\n") and "\r" not in text)
check("no temporary file is left behind", sorted(p.name for p in d1.iterdir()) == [lg.MARKER])
before = (d1 / lg.MARKER).read_bytes()
rc = lg.create_marker(d1, probe=Fake(), confirm=lambda: True, say=quiet, now_utc="2027-01-01T00:00:00Z")
check("a second creation is refused and never overwrites", rc == 1 and (d1 / lg.MARKER).read_bytes() == before)

d = folder("create_race")
gate = threading.Barrier(2)
results = []
def racer():
    results.append(lg.create_marker(d, probe=Fake(), confirm=lambda: gate.wait(10) is not None, say=quiet, now_utc=NOW))
threads = [threading.Thread(target=racer) for _ in range(2)]
[t.start() for t in threads]
[t.join(30) for t in threads]
check("two creations at the same moment: exactly one wins, the marker is valid, no temp files",
      sorted(results) == [0, 1] and kind(d) == lg.LIVE and sorted(p.name for p in d.iterdir()) == [lg.MARKER],
      f"{results} {sorted(p.name for p in d.iterdir())}")

d = folder("create_no")
check("creation without the owner's confirmation does nothing",
      lg.create_marker(d, probe=Fake(), confirm=lambda: False, say=quiet) == 1 and not any(d.iterdir()))

refusals = {
    "a Git checkout": (lambda d: (d / ".git").mkdir(), {}),
    "Git in a parent folder": (lambda d: (d.parent / ".git").mkdir() if d.parent.name == "gitparent" else None, {}),
    f"{lg.FORCE_OFF} set": (None, dict(env={lg.FORCE_OFF: "1"})),
    "a CI machine (CI)": (None, dict(env={"CI": "true"})),
    "a CI machine (GITHUB_ACTIONS)": (None, dict(env={"GITHUB_ACTIONS": "true"})),
    "not Windows": (None, dict(platform="linux")),
    "inside OneDrive": (None, dict(onedrive=[str(BASE)])),
    "a network drive": (None, dict(drive={"type": "remote", "subst": False, "known": True, "fs": "NTFS"})),
    "a subst drive": (None, dict(drive={"type": "fixed", "subst": True, "known": True, "fs": "NTFS"})),
    "an unrecognised drive": (None, dict(drive={"type": "fixed", "subst": False, "known": False, "fs": "NTFS"})),
    "a non-NTFS drive": (None, dict(drive={"type": "fixed", "subst": False, "known": True, "fs": "FAT32"})),
    "an unreadable machine identity": (None, dict(machine=None)),
}
for n, (prep, kw) in refusals.items():
    d = folder(f"refuse/{len(R)}") if n != "Git in a parent folder" else folder("refuse/gitparent/child")
    if prep:
        prep(d)
    rc = lg.create_marker(d, probe=Fake(**kw), confirm=lambda: True, say=quiet, now_utc=NOW)
    check(f"creation refused: {n}", rc == 1 and not (d / lg.MARKER).exists() and not list(d.glob("*.tmp")))
d = folder("refuse/marker_above/child")
(d.parent / lg.MARKER).write_text("{}")
check("creation refused: a marker in a parent folder",
      lg.create_marker(d, probe=Fake(), confirm=lambda: True, say=quiet) == 1 and not (d / lg.MARKER).exists())

real_stdin = sys.stdin
try:
    sys.stdin = io.StringIO("LIVE\n")                    # typed answer, but not an interactive console
    out = []
    ok = lg._interactive_confirm(say=out.append) is False
    d = folder("create_cli")
    rc = lg.main(["--create-marker"], here=d, probe=Fake(), say=out.append)
finally:
    sys.stdin = real_stdin
check("production creation needs an interactive console (piped input refused)", ok and rc == 1
      and not (d / lg.MARKER).exists())

# ---------------------------------------------------------------- 2. identity: DEV / UNKNOWN / CONFLICT
p = Fake()
d = folder("empty")
check("no marker, no Git -> UNKNOWN (and the machine identity is never even read)",
      kind(d, p) == lg.UNKNOWN and p.machine_calls == 0)
d = folder("dev"); (d / ".git").mkdir()
check("Git checkout without a marker -> DEV", kind(d) == lg.DEV)
d = folder("devparent/sub/deeper"); (BASE / "devparent" / ".git").write_text("gitdir: elsewhere")
check("Git in a parent folder (or a .git file) -> DEV", kind(d) == lg.DEV)
d = live_folder("conflict"); (d / ".git").mkdir()
check("marker + Git -> CONFLICT", kind(d) == lg.CONFLICT)
d = folder("conflict2/child"); (d / ".git").mkdir(); shutil.copy2(d1 / lg.MARKER, d.parent / lg.MARKER)
check("marker in a parent + Git -> CONFLICT", kind(d) == lg.CONFLICT)
d = folder("above/child"); shutil.copy2(d1 / lg.MARKER, d.parent / lg.MARKER)
check("marker only in a parent folder -> UNKNOWN", kind(d) == lg.UNKNOWN and "parent" in why(d))

d = live_folder("forced")
check(f"{lg.FORCE_OFF} switches a valid LIVE off", kind(d, Fake(env={lg.FORCE_OFF: "1"})) == lg.UNKNOWN)
check(f"{lg.FORCE_OFF}='0' also switches it off (any value)", kind(d, Fake(env={lg.FORCE_OFF: "0"})) == lg.UNKNOWN)
d = folder("granting")
grant = {"TRADING_BOT_LIVE": "1", "LIVE": "yes", "LIVE_INSTANCE": "1", lg.FORCE_OFF: "", "TRADING_BOT_ENV": "live"}
check("no environment variable can make a folder LIVE", kind(d, Fake(env=grant)) == lg.UNKNOWN)
d = live_folder("platforms")
check("never LIVE on Linux or macOS, even with a valid marker",
      kind(d, Fake(platform="linux")) == lg.UNKNOWN and kind(d, Fake(platform="darwin")) == lg.UNKNOWN)
check("another machine -> UNKNOWN", kind(d, Fake(machine="99999999-other-machine")) == lg.UNKNOWN
      and "another machine" in why(d, Fake(machine="99999999-other-machine")))
check("machine identity unreadable -> UNKNOWN", kind(d, Fake(machine=None)) == lg.UNKNOWN)
p = Fake(machine=RuntimeError("boom"))
i = lg.identity(d, p)
check("an error while checking -> UNKNOWN, never an exception", i.kind == lg.UNKNOWN and "RuntimeError" in i.reasons[0])
check("is_live() agrees", lg.is_live(d, Fake()) and not lg.is_live(d, Fake(platform="linux")))

# ---------------------------------------------------------------- 3. copies, moves, restores
src = live_folder("copysrc")
d = folder("copy_marker_only"); shutil.copy2(src / lg.MARKER, d / lg.MARKER)
check("the marker copied alone into another folder -> UNKNOWN", kind(d) == lg.UNKNOWN and "another folder" in why(d))
shutil.copytree(src, BASE / "copy_whole")
check("the whole folder copied elsewhere -> UNKNOWN", kind(BASE / "copy_whole") == lg.UNKNOWN)
os.rename(src, BASE / "copysrc_moved")
check("the folder moved or renamed -> UNKNOWN", kind(BASE / "copysrc_moved") == lg.UNKNOWN)
shutil.copytree(BASE / "copysrc_moved", src)              # same path again, but a new folder (like a restore)
check("a restored copy at the same path -> UNKNOWN (new folder identity)",
      kind(src) == lg.UNKNOWN and "another copy" in why(src), why(src))

# ---------------------------------------------------------------- 4. malformed markers
d = live_folder("bad")
good = (d / lg.MARKER).read_bytes()
g = json.loads(good)
def variant(**kw): return json.dumps({**g, **kw}).encode()
bad = {
    "empty file": b"",
    "over 4096 bytes": good + b" " * 5000,
    "not JSON": b"not json at all",
    "a JSON list": b"[]",
    "a byte-order mark": b"\xef\xbb\xbf" + good,
    "invalid UTF-8": b"\xff\xfe\x00{",
    "an extra field": variant(extra="x"),
    "a missing field": json.dumps({k: v for k, v in g.items() if k != "machine_sha256"}).encode(),
    "a duplicate key": good.replace(b'"schema"', b'"schema": "trading-bot-live-marker/1", "schema"', 1),
    "a number instead of text": variant(machine_sha256=123),
    "null instead of text": variant(folder_sha256=None),
    "an unsupported schema": variant(schema="trading-bot-live-marker/2"),
    "an upper-case fingerprint": variant(folder_sha256=g["folder_sha256"].upper()),
    "a short fingerprint": variant(folder_id_sha256=g["folder_id_sha256"][:63]),
    "a malformed time": variant(created_utc="yesterday"),
    "NaN": good.replace(b"{", b'{"nan": NaN, ', 1),
    "a nested object": variant(schema={"v": 1}),
}
for n, content in bad.items():
    (d / lg.MARKER).write_bytes(content)
    check(f"malformed marker refused: {n}", kind(d) == lg.UNKNOWN, why(d))
(d / lg.MARKER).write_bytes(good)
check("the good marker written back checks out again", kind(d) == lg.LIVE, why(d))
check("parse_marker accepts the good marker and nothing else",
      lg.parse_marker(good)[1] is None and all(lg.parse_marker(c)[0] is None for c in bad.values()))

# ---------------------------------------------------------------- 5. links, junctions, redirects
d = live_folder("hardlink")
other = BASE / "hardlink_other"
try:
    os.link(str(d / lg.MARKER), str(other))
except OSError as e:
    skip("marker with an extra hard link", type(e).__name__)
else:
    check("marker with an extra hard link -> UNKNOWN", kind(d) == lg.UNKNOWN and "hard link" in why(d))
    other.unlink()
    check("hard link removed -> LIVE again", kind(d) == lg.LIVE)

d = live_folder("marker_link")
real_marker = BASE / "marker_link_target"
os.replace(d / lg.MARKER, real_marker)
how = make_link(d / lg.MARKER, real_marker)
if how == "symlink":
    check("marker that is a symlink -> UNKNOWN", kind(d) == lg.UNKNOWN)
else:
    skip("marker that is a symlink", "no symlink permission here")
d = folder("marker_dir"); (d / lg.MARKER).mkdir()
check("marker that is a folder -> UNKNOWN", kind(d) == lg.UNKNOWN)

target = live_folder("via_link_target")
how = make_link(BASE / "via_link", target)
if how:
    check(f"the live folder reached through a {how} -> UNKNOWN", kind(BASE / "via_link") == lg.UNKNOWN,
          why(BASE / "via_link"))
    check(f"a program started through a {how} -> UNKNOWN",
          kind(target, Fake(invoked=[str(BASE / "via_link" / "terminal.py")])) == lg.UNKNOWN)
    check("the real folder itself is still LIVE", kind(target) == lg.LIVE)
else:
    skip("folder reached through a symlink or junction", "neither can be created here")

d = live_folder("data_link")
outside = folder("data_link_outside")
how = make_link(d / "data", outside)
if how:
    check(f"data/ as a {how} to somewhere else -> UNKNOWN", kind(d) == lg.UNKNOWN and "data/" in why(d), why(d))
else:
    skip("data/ as a link", "neither a symlink nor a junction can be created here")
d = live_folder("data_plain"); (d / "data").mkdir(); (d / "backups").mkdir()
check("plain data/ and backups/ folders are fine", kind(d) == lg.LIVE, why(d))

d = live_folder("onedrive")
check("inside OneDrive -> UNKNOWN", kind(d, Fake(onedrive=[str(BASE)])) == lg.UNKNOWN)
for n, drive in {"a network drive": {"type": "remote", "subst": False, "known": True, "fs": "NTFS"},
                 "a removable drive": {"type": "removable", "subst": False, "known": True, "fs": "NTFS"},
                 "a subst drive": {"type": "fixed", "subst": True, "known": True, "fs": "NTFS"},
                 "an unrecognised drive": {"type": "fixed", "subst": False, "known": False, "fs": "NTFS"},
                 "a FAT32 drive": {"type": "fixed", "subst": False, "known": True, "fs": "FAT32"}}.items():
    check(f"on {n} -> UNKNOWN", kind(d, Fake(drive=drive)) == lg.UNKNOWN)

class Unc(Fake):
    def realpath(self, p): return "\\\\server\\share\\cmd"
check("a folder that resolves to a network share -> UNKNOWN", kind(d, Unc()) == lg.UNKNOWN)
class Moved(Fake):
    def longpath(self, p): return str(p) + "_elsewhere"
check("a folder that resolves somewhere else (mapped/redirected) -> UNKNOWN", kind(d, Moved()) == lg.UNKNOWN)
class Blind(Fake):
    def is_redirected(self, p): return True             # e.g. a folder that can't be inspected
check("a folder that can't be inspected counts as redirected -> UNKNOWN", kind(d, Blind()) == lg.UNKNOWN)

# ---------------------------------------------------------------- 6. never cached, refusals, command line
d = live_folder("revalidate")
check("valid now", kind(d) == lg.LIVE)
(d / lg.MARKER).unlink()
try:
    lg.require_live("the OneDrive backup", d, Fake())
    refused = None
except lg.NotLive as e:
    refused = e
check("checked again on every call: marker removed -> refused at once", kind(d) == lg.UNKNOWN and refused is not None
      and str(refused).startswith("Refused: the OneDrive backup") and refused.identity.kind == lg.UNKNOWN)
check("NotLive is an ordinary error (callers decide the exit code)", isinstance(refused, RuntimeError)
      and not isinstance(refused, SystemExit))

d = live_folder("cli")
out = []
check("--status: exit 0 when LIVE", lg.main(["--status"], here=d, probe=Fake(), say=out.append) == 0 and out[-1].startswith("LIVE"))
check("--status: exit 3 when not LIVE", lg.main(["--status"], here=d, probe=Fake(platform="linux"), say=out.append) == 3)
n = len(out)
check("--require-live: exit 0 when LIVE, silent",
      lg.main(["--require-live", "x"], here=d, probe=Fake(), say=out.append) == 0 and len(out) == n)
check("--require-live: exit 3 and one 'Refused' line when not LIVE",
      lg.main(["--require-live", "scheduled task"], here=folder("cli_dev"), probe=Fake(), say=out.append) == 3
      and len(out) == n + 1 and out[-1].startswith("Refused: scheduled task"))
SEEN.extend(out)

# ---------------------------------------------------------------- 7. write destinations
root = folder("dest")
(root / "data").mkdir()
check("a plain folder inside its root is a safe destination", lg.destination_problems(root / "data", root, Fake()) == [])
check("a not-yet-existing file inside its root is fine", lg.destination_problems(root / "data" / "new" / "f.json", root, Fake()) == [])
check("a folder outside its root is refused", "outside the folder it must stay in" in lg.destination_problems(BASE, root, Fake()))
check("a destination inside OneDrive is refused", "inside OneDrive" in lg.destination_problems(root / "data", root, Fake(onedrive=[str(root)])))
check("a destination on a network drive is refused (Windows)",
      lg.destination_problems(root / "data", root, Fake(drive={"type": "remote", "subst": False, "known": True, "fs": "NTFS"})) != [])
out_dir = folder("dest_outside")
how = make_link(root / "linked", out_dir)
if how:
    probs = lg.destination_problems(root / "linked" / "file.json", root, Fake())
    check(f"a destination through a {how} is refused", any("junction" in x for x in probs) and "outside the folder it must stay in" in probs, probs)
else:
    skip("destination through a link", "neither a symlink nor a junction can be created here")
try:
    lg.require_safe_destination(BASE, root, Fake(), what="the backup folder")
    raised = False
except lg.UnsafeDestination as e:
    raised = str(e).startswith("Refused: the backup folder")
check("require_safe_destination raises UnsafeDestination", raised)

# ---------------------------------------------------------------- 8. the real probe, without touching anything real
class NoMachine(lg.SystemProbe):
    def machine_id(self): raise AssertionError("the real machine identifier must not be read")
check("this repository checkout is DEV with the real probe (machine identity not read)",
      lg.identity(ROOT, NoMachine()).kind == lg.DEV)
check("an empty temp folder is UNKNOWN with the real probe", lg.identity(folder("realprobe"), NoMachine()).kind == lg.UNKNOWN)
if sys.platform != "win32":
    check("off Windows the real probe has no machine identity", lg.SystemProbe().machine_id() is None)

# ---------------------------------------------------------------- 9. no leaks, standard library only
leaks = [r for r in SEEN if str(BASE) in r or os.path.normcase(str(BASE)) in r or MACHINE in r
         or any(g[k] in r for k in lg.FINGERPRINTS)]
check(f"no message contains a path, machine identifier or fingerprint ({len(SEEN)} checked)", not leaks, leaks[:3])
tree = ast.parse((ROOT / "live_guard.py").read_text(encoding="utf-8"))
mods = {n.name.split(".")[0] for x in ast.walk(tree) if isinstance(x, ast.Import) for n in x.names}
mods |= {x.module.split(".")[0] for x in ast.walk(tree) if isinstance(x, ast.ImportFrom) and x.module}
std = set(getattr(sys, "stdlib_module_names", ()))
check("live_guard.py imports only the standard library", std and mods <= std, sorted(mods - std))
check("live_guard.py has no network or subprocess code",
      not mods & {"socket", "urllib", "http", "subprocess", "ssl", "requests"}, sorted(mods))

shutil.rmtree(BASE, ignore_errors=True)
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
