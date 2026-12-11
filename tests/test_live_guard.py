"""live_guard.py: who counts as the LIVE terminal folder. Synthetic only: every check runs in throwaway temp folders
with a fake machine identifier, fake drives and fake OneDrive folders (the Fake probe below). It never reads the real
machine identifier, a real marker, credentials or trading data, and it never creates a marker outside its own temp
folder. Cases the operating system can't set up here (for example a symlink without permission) are printed as
SKIP lines, never counted as passes. On Windows the junction checks always use real `mklink /J` junctions and the
real redirect probe, and a few read-only checks call the real Win32 drive/path functions on the temp folder (never
the machine identifier); the last line counts both, plus the skips, so CI shows them."""
import _isolation; _isolation.ensure_active()  # noqa: E702,I001  (test guard: must stay the first statement)
import ast, io, json, os, shutil, subprocess, sys, tempfile, threading, types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import live_guard as lg  # noqa: E402

R = []
COUNT = {"skipped": 0, "junction": 0, "win32": 0, "casefs": 0}       # real (not mocked) Windows coverage, shown on the last line
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)
def skip(n, why): COUNT["skipped"] += 1; print(f"SKIP {n} ({why})")
def real_check(kind_, n, c, i=''):
    check(f"[real {kind_}] {n}", c, i)
    COUNT[kind_] += bool(c)
def quiet(*a, **k): pass

MACHINE = "00000000-1111-2222-3333-synthetic000"
NOW = "2026-12-10T00:00:00Z"


class Fake(lg.SystemProbe):
    """Real file system for links/stat in the temp folder; everything machine-specific is synthetic."""
    def __init__(self, machine=MACHINE, platform="win32", env=None, drive=None, onedrive=(), invoked=(),
                 faults=(), stat_faults=()):
        super().__init__()
        self.platform, self.env, self._machine = platform, dict(env or {}), machine
        self._drive = dict(drive or {"type": "fixed", "subst": False, "known": True, "fs": "NTFS"})
        self._onedrive, self._invoked, self.machine_calls = list(onedrive), list(invoked), 0
        self.faults, self.stat_faults = {str(f) for f in faults}, {str(f) for f in stat_faults}
    def lstat(self, p):                                  # injected fault: this entry can't be inspected
        if str(p) in self.faults:
            raise PermissionError(13, "synthetic: access denied")
        return super().lstat(p)
    def stat(self, p):
        if str(p) in self.stat_faults:
            raise PermissionError(13, "synthetic: access denied")
        return super().stat(p)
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
        r = subprocess.run([_isolation.CMD_EXE, "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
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
(target / "terminal.py").write_text("# synthetic\n")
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

# ---------------------------------------------------------------- C1. the opt-out and markers in parent folders
d = live_folder("c1/optout")
for n, v in {"empty": "", "whitespace only": "  \t ", "'0'": "0", "'false'": "false"}.items():
    check(f"{lg.FORCE_OFF} present but {n} switches a valid LIVE off",
          kind(d, Fake(env={lg.FORCE_OFF: v})) == lg.UNKNOWN and lg.FORCE_OFF in why(d, Fake(env={lg.FORCE_OFF: v})))
check("...and without the variable the same folder is LIVE", kind(d) == lg.LIVE)
for n, v in {"empty": "", "whitespace only": "   "}.items():
    e = folder(f"c1/create_{len(R)}")
    rc = lg.create_marker(e, probe=Fake(env={lg.FORCE_OFF: v}), confirm=lambda: True, say=quiet, now_utc=NOW)
    check(f"creation refused when {lg.FORCE_OFF} is present but {n}", rc == 1 and not any(e.iterdir()))
e = folder("c1/ci_empty")
check("creation refused when CI is present but empty",
      lg.create_marker(e, probe=Fake(env={"CI": ""}), confirm=lambda: True, say=quiet, now_utc=NOW) == 1
      and not any(e.iterdir()))
d = live_folder("c1/nested/inner")
check("valid local marker, nothing above -> LIVE", kind(d) == lg.LIVE)
(d.parent / lg.MARKER).write_text("{}")
check("valid local marker + a marker in the parent -> UNKNOWN", kind(d) == lg.UNKNOWN and "parent" in why(d), why(d))
(d.parent / lg.MARKER).unlink()
shutil.copy2(d / lg.MARKER, d.parent.parent / lg.MARKER)       # a well-formed marker two levels up
check("valid local marker + a well-formed marker two levels up -> UNKNOWN", kind(d) == lg.UNKNOWN and "parent" in why(d))
(d.parent.parent / lg.MARKER).unlink()
check("ancestor marker removed -> LIVE again", kind(d) == lg.LIVE)

# ---------------------------------------------------------------- C2. fail closed when something can't be inspected
d = live_folder("c2/work")
check("control: the folder is LIVE without injected faults", kind(d) == lg.LIVE)
for n, f in {"the folder's own .git entry": d / ".git", "a parent's .git entry": d.parent / ".git",
             "the drive root's .git entry": Path(d.anchor) / ".git", "a parent's marker entry": d.parent / lg.MARKER,
             "the local marker entry": d / lg.MARKER}.items():
    p_ = Fake(faults=[f])
    check(f"{n} can't be inspected -> UNKNOWN, never 'absent'", kind(d, p_) == lg.UNKNOWN and "inspected" in why(d, p_),
          why(d, p_))
p_ = Fake(faults=[d / "data"])
check("data/ can't be inspected -> UNKNOWN", kind(d, p_) == lg.UNKNOWN and "data/" in why(d, p_), why(d, p_))
inv = folder("c2/started_from") / "terminal.py"
inv.write_text("# synthetic\n")
p_ = Fake(invoked=[str(inv)], faults=[inv.parent])
check("the started script's folder can't be inspected -> UNKNOWN", kind(d, p_) == lg.UNKNOWN, why(d, p_))
dev_like = folder("c2/dev"); (dev_like / ".git").mkdir()
check("an unreadable .git is not mistaken for 'no Git' (UNKNOWN, not LIVE or DEV)",
      kind(dev_like, Fake(faults=[dev_like / ".git"])) == lg.UNKNOWN)
for n, cls in {"PermissionError": PermissionError(13, "x"), "NotADirectoryError": NotADirectoryError(20, "x"),
               "an unexpected OSError": OSError(5, "x")}.items():
    class Raising(Fake):
        def lstat(self, p, _e=cls): raise _e
    try:
        Raising().present(d)
        ok = False
    except lg.InspectionError as e:
        ok = str(d) not in str(e)
    check(f"present(): {n} raises InspectionError (no path in the message)", ok)
class Gone(Fake):
    def lstat(self, p): raise FileNotFoundError(2, "x")
check("present(): only a confirmed 'not found' counts as absent", Gone().present(d) is False)
root = folder("c2/dest"); (root / "data").mkdir()
probs = lg.destination_problems(root / "data" / "new.json", root, Fake(faults=[root / "data"]))
check("destination: an unreadable folder on the way is refused", any("could not be inspected" in x for x in probs), probs)
probs = lg.destination_problems(root / "data" / "new.json", root, Fake(faults=[root / "data" / "new.json"]))
check("destination: an unreadable target entry is refused (not treated as 'new')",
      any("could not be inspected" in x for x in probs), probs)
probs = lg.destination_problems(root / "data" / "x" / "y.json", root, Fake(faults=[root.parent]))
check("destination: an unreadable ancestor above the root is refused", probs != [], probs)
e = folder("c2/create")
rc = lg.create_marker(e, probe=Fake(faults=[e / ".git"]), confirm=lambda: True, say=quiet, now_utc=NOW)
check("creation refused when .git can't be inspected (no marker, no temp file)", rc == 1 and not any(e.iterdir()))
e = folder("c2/create_above/child")
rc = lg.create_marker(e, probe=Fake(faults=[e.parent / lg.MARKER]), confirm=lambda: True, say=quiet, now_utc=NOW)
check("creation refused when a parent's marker entry can't be inspected", rc == 1 and not any(e.iterdir()))

# ---------------------------------------------------------------- C3. "inside its folder" by file-system identity
root = folder("c3/root"); (root / "data").mkdir(); (root / "data" / "a").mkdir()
sib = folder("c3/root_sibling")
check("nested existing folder inside the root -> fine", lg.destination_problems(root / "data" / "a", root, Fake()) == [])
check("nested not-yet-existing path (judged through its existing folders) -> fine",
      lg.destination_problems(root / "data" / "a" / "b" / "c" / "f.json", root, Fake()) == [])
check("the root itself -> fine", lg.destination_problems(root, root, Fake()) == [])
check("a sibling whose name starts with the root's name -> refused",
      "outside the folder it must stay in" in lg.destination_problems(sib / "f.json", root, Fake()))
check("the root's parent -> refused", "outside the folder it must stay in" in lg.destination_problems(root.parent, root, Fake()))
check("a root that doesn't exist -> refused (ancestry can't be established)",
      lg.destination_problems(root / "data", root / "missing_root", Fake()) != [])

class CaseSensitiveIds(Fake):
    """Synthetic identity provider: folders whose names differ only by case are different folders (as on a
    case-sensitive directory), and path text is taken as given."""
    def realpath(self, p): return os.path.abspath(str(p))
    def file_id(self, p): return ("synthetic", str(p))
lower = folder("c3/case/caseroot")
upper = BASE / "c3" / "case" / "CASEROOT"
upper.mkdir(exist_ok=True)                          # same folder on Windows, a second one on Linux
probs = lg.destination_problems(upper / "f.json", lower, CaseSensitiveIds())
check("a case-distinct root is a different folder -> refused, whatever the path text says",
      "outside the folder it must stay in" in probs, probs)
check("the exact root under the same identity provider -> fine",
      lg.destination_problems(lower / "f.json", lower, CaseSensitiveIds()) == [])
class OtherRootId(Fake):
    """The folder at the root's path reports a different identity each time (as if it were swapped)."""
    n = 0
    def file_id(self, p):
        if os.path.normcase(str(p)) != os.path.normcase(str(root)):
            return super().file_id(p)
        OtherRootId.n += 1
        return ("swapped", OtherRootId.n)
check("path text says inside but the identities differ -> refused (identity decides)",
      "outside the folder it must stay in" in lg.destination_problems(root / "data", root, OtherRootId()))
probs = lg.destination_problems(root / "data" / "f.json", root, Fake(stat_faults=[root / "data"]))
check("an ancestor whose identity can't be read -> refused", any("could not establish" in x for x in probs), probs)
probs = lg.destination_problems(root / "data" / "f.json", root, Fake(stat_faults=[root]))
check("a root whose identity can't be read -> refused", any("could not establish" in x for x in probs), probs)
class NoIdentity(Fake):
    def stat(self, p): return types.SimpleNamespace(st_dev=0, st_ino=0, st_mode=0o040755)
check("a file system without file identities -> refused",
      any("could not establish" in x for x in lg.destination_problems(root / "data", root, NoIdentity())))

# ---------------------------------------------------------------- C4. everything checked again after confirmation
def c4(name, change, probe=None):
    """Create a marker, but `change` the world while the owner is confirming. Must refuse, leaving no marker and no
    temporary file anywhere in the test area of this case."""
    area = folder(f"c4/{name}")
    d = area / "work"; d.mkdir()
    pr = probe or Fake()
    def confirm():
        change(d, pr)
        return True
    out = []
    rc = lg.create_marker(d, probe=pr, confirm=confirm, say=out.append, now_utc=NOW)
    places = [x for x in (d, area / "old") if x.is_dir()]   # the folder, and the original if it was moved away
    left = sorted(x.name for pl in places for x in pl.iterdir() if x.name == lg.MARKER or x.name.endswith(".tmp"))
    return rc, left, out
def replace_folder(d, pr): os.rename(d, d.with_name("old")); d.mkdir()
def git_here(d, pr): (d / ".git").mkdir()
def git_above(d, pr): (d.parent / ".git").mkdir()
def marker_above(d, pr): (d.parent / lg.MARKER).write_text("{}")
def opt_out(d, pr): pr.env[lg.FORCE_OFF] = ""
def into_onedrive(d, pr): pr._onedrive.append(str(d.parent))
def onto_network(d, pr): pr._drive["type"] = "remote"
def unreadable(d, pr): pr.faults.add(str(d / ".git"))
for n, ch in {"the folder was replaced by a new one": replace_folder, "it became a Git checkout": git_here,
              "a parent became a Git checkout": git_above, "a marker appeared in a parent": marker_above,
              f"{lg.FORCE_OFF} was set (empty)": opt_out, "it is now inside OneDrive": into_onedrive,
              "it is now on a network drive": onto_network, "it can no longer be inspected": unreadable}.items():
    rc, left, out = c4(f"{len(R)}", ch)
    check(f"changed during confirmation ({n}) -> refused, no marker, no temp file", rc == 1 and not left
          and out and "after confirmation" in out[-1], (rc, left, out[-1:] if out else out))
    SEEN.extend(out)
def to_link(d, pr):
    os.rename(d, d.with_name("old"))
    COUNT["_how"] = make_link(d, d.with_name("old"))
rc, left, out = c4("relinked", to_link)
if COUNT.pop("_how", None):
    check("swapped for a link to the original folder during confirmation -> refused, nothing created",
          rc == 1 and not left, (rc, left, out[-1:]))
else:
    skip("swapped for a link during confirmation", "neither a symlink nor a junction can be created here")
rc, left, out = c4("unchanged", lambda d, pr: None)
check("control: nothing changed during confirmation -> created", rc == 0 and left == [lg.MARKER], (rc, left, out))

# ---------------------------------------------------------------- C7. the opened marker is checked again
def stat_like(st, **kw):
    f = {k: getattr(st, k) for k in ("st_mode", "st_ino", "st_dev", "st_nlink", "st_size")}
    f["st_file_attributes"] = getattr(st, "st_file_attributes", 0)
    f.update(kw)
    return types.SimpleNamespace(**f)
d = live_folder("c7")
check("control: LIVE", kind(d) == lg.LIVE)
for n, kw in {"is a different file": dict(st_ino="other"), "is on another volume": dict(st_dev="other"),
              "has an extra hard link": dict(st_nlink=2), "is a reparse point": dict(st_file_attributes=0x400),
              "is not a regular file": dict(st_mode=0o040755), "has another size": dict(st_size=1)}.items():
    class Opened(Fake):
        def fstat(self, fd, _kw=kw): return stat_like(super().fstat(fd), **_kw)
    check(f"the opened marker {n} -> UNKNOWN", kind(d, Opened()) == lg.UNKNOWN, why(d, Opened()))
good7 = (d / lg.MARKER).read_bytes()
class SwapBeforeOpen(Fake):
    def open_read(self, p):                          # another file put in place between inspection and opening
        tmp = Path(str(p) + ".swap")
        tmp.write_bytes(Path(p).read_bytes())
        os.replace(tmp, p)
        return super().open_read(p)
i7 = ident(d, SwapBeforeOpen())
check("marker replaced between inspection and opening -> UNKNOWN",
      i7.kind == lg.UNKNOWN and "between inspection and opening" in "; ".join(i7.reasons), i7.reasons)
(d / lg.MARKER).write_bytes(good7)
if sys.platform != "win32":                         # Windows refuses to replace a file that is open
    class SwapAfterOpen(Fake):
        def open_read(self, p):
            fd = super().open_read(p)
            tmp = Path(str(p) + ".swap")
            tmp.write_bytes(Path(p).read_bytes())
            os.replace(tmp, p)
            return fd
    check("marker replaced after opening, while being read -> UNKNOWN", kind(d, SwapAfterOpen()) == lg.UNKNOWN)
else:
    skip("marker replaced after opening", "Windows doesn't allow replacing an open file")
(d / lg.MARKER).write_bytes(good7)
check("the marker written back checks out again", kind(d) == lg.LIVE, why(d))

# ---------------------------------------------------------------- C5 + C6. real Windows junctions and Win32 calls
class RealNoMachine(lg.SystemProbe):
    """The real operating system, except the machine identifier, which must never be read in tests."""
    def machine_id(self): raise AssertionError("the real machine identifier must not be read")
def mklink_j(link, target):
    r = subprocess.run([_isolation.CMD_EXE, "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    return r.returncode == 0 and os.path.isdir(link)
if sys.platform == "win32":
    jt = live_folder("c5/target")
    ok = mklink_j(BASE / "c5" / "via_junction", jt)
    real_check("junction", "mklink /J creates a junction to a live folder", ok)
    if ok:
        real = RealNoMachine()
        real_check("junction", "the real redirect probe sees the junction", real.is_redirected(BASE / "c5" / "via_junction"))
        real_check("junction", "the real redirect probe sees no redirect on the plain folder", not real.is_redirected(jt))
        real_check("junction", "the live folder reached through the junction -> UNKNOWN",
                   kind(BASE / "c5" / "via_junction") == lg.UNKNOWN, why(BASE / "c5" / "via_junction"))
        real_check("junction", "the real folder itself is still LIVE", kind(jt) == lg.LIVE, why(jt))
    dj = live_folder("c5/data_junction")
    outside_j = folder("c5/data_outside")
    ok = mklink_j(dj / "data", outside_j)
    real_check("junction", "mklink /J creates data/ as a junction", ok)
    if ok:
        real_check("junction", "data/ as a junction -> UNKNOWN", kind(dj) == lg.UNKNOWN and "data/" in why(dj), why(dj))
    rj = folder("c5/dest_root")
    ok = mklink_j(rj / "linked", folder("c5/dest_elsewhere"))
    real_check("junction", "mklink /J creates a junction inside a destination root", ok)
    if ok:
        probs = lg.destination_problems(rj / "linked" / "deeper" / "f.json", rj, RealNoMachine())
        real_check("junction", "a destination below a junction (real probes) -> refused",
                   any("junction" in x for x in probs), probs)
    # C6: the real Win32 calls, read-only, on the synthetic temp folder (never the machine identifier)
    real = RealNoMachine()
    k = lg._kernel32()
    real_check("win32", "kernel32 prototypes are declared (argtypes/restype)",
               all(getattr(k, f).argtypes and getattr(k, f).restype is not None
                   for f in ("GetLongPathNameW", "GetDriveTypeW", "QueryDosDeviceW", "GetVolumeInformationW")))
    info = real.drive_info(str(BASE))
    real_check("win32", "real drive probe: the temp folder's drive is a known, fixed, non-subst drive",
               info["type"] == "fixed" and info["known"] and not info["subst"], info)
    real_check("win32", "real drive probe: the file system name is read", bool(info["fs"]), info)
    real_check("win32", "real long-path probe returns the same folder",
               os.path.normcase(real.longpath(str(BASE))) == os.path.normcase(str(BASE)))
    real_check("win32", "real folder identity is available", real.folder_id(BASE) is not None)
    real_check("win32", "real destination check of a plain temp folder finds no problem",
               lg.destination_problems(BASE / "c6" / "new.json", BASE, real) == [],
               lg.destination_problems(BASE / "c6" / "new.json", BASE, real))
else:
    skip("Windows junction checks (mklink /J) and real Win32 calls", "not Windows; Linux symlink checks above still run")

# ---------------------------------------------------------------- R2-1. marker fingerprints keep the path's exact case
class CaseExact(Fake):
    """Synthetic case-sensitive file system: path text taken exactly as given, and folders whose names differ only by
    case are different folders. Records every path whose identity is looked up."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.looked_up = []
    def realpath(self, p): return os.path.abspath(str(p))
    def file_id(self, p):
        self.looked_up.append(str(p))
        return ("synthetic", str(p))
pr = CaseExact()
upper_d = folder("r21/syn/MarkedFolder")
rc = lg.create_marker(upper_d, probe=pr, confirm=lambda: True, say=quiet, now_utc=NOW)
check("R2-1: marker created in a mixed-case folder (synthetic case-sensitive identities)", rc == 0)
check("R2-1: the original marked folder stays LIVE", kind(upper_d, CaseExact()) == lg.LIVE, why(upper_d, CaseExact()))
check("R2-1: folder identity is looked up on the exact-case path, never a case-folded one",
      pr.looked_up and all(x == str(upper_d) for x in pr.looked_up), pr.looked_up[:2])
lower_d = BASE / "r21" / "syn" / "markedfolder"
if not lower_d.exists():                       # Linux: a real second folder; Windows: the same folder, other spelling
    lower_d.mkdir()
    shutil.copy2(upper_d / lg.MARKER, lower_d / lg.MARKER)
check("R2-1: a case-different folder with the copied (or same) marker -> UNKNOWN, never LIVE",
      kind(lower_d, CaseExact()) == lg.UNKNOWN, why(lower_d, CaseExact()))
check("R2-1: ...because both the folder and its identity differ",
      "another folder" in why(lower_d, CaseExact()) and "another copy" in why(lower_d, CaseExact()))
check("R2-1: creation and validation use the same fingerprint rules",
      lg.expected_fingerprints(upper_d, CaseExact()) == {k: v for k, v in json.loads(
          (upper_d / lg.MARKER).read_bytes()).items() if k in lg.FINGERPRINTS})
d_if = live_folder("r21/idfail")
p_ = Fake(stat_faults=[d_if])
check("R2-1: the folder's identity can't be looked up -> UNKNOWN", kind(d_if) == lg.LIVE and kind(d_if, p_) == lg.UNKNOWN
      and "identity could not be read" in why(d_if, p_), why(d_if, p_))
# real file system: two folders that differ only by case (always possible on Linux; on Windows only in a folder
# whose case sensitivity can be switched on, which needs no change outside the temp folder)
cs = folder("r21/real")
case_ok = sys.platform != "win32"
if sys.platform == "win32":
    r = subprocess.run([_isolation.FSUTIL_EXE, "file", "setCaseSensitiveInfo", str(cs), "enable"], capture_output=True)
    case_ok = r.returncode == 0
if case_ok:
    try:
        (cs / "Mark").mkdir()
        (cs / "mark").mkdir()
        case_ok = (cs / "Mark").stat().st_ino != (cs / "mark").stat().st_ino
    except OSError:
        case_ok = False
if case_ok:
    rc = lg.create_marker(cs / "Mark", probe=Fake(), confirm=lambda: True, say=quiet, now_utc=NOW)
    shutil.copy2(cs / "Mark" / lg.MARKER, cs / "mark" / lg.MARKER)
    check("R2-1 [real case-sensitive folders]: the marked folder is LIVE", rc == 0 and kind(cs / "Mark") == lg.LIVE,
          why(cs / "Mark"))
    check("R2-1 [real case-sensitive folders]: its case-different sibling with a copied marker -> UNKNOWN",
          kind(cs / "mark") == lg.UNKNOWN, why(cs / "mark"))
    if sys.platform == "win32":
        COUNT["casefs"] += 2
else:
    skip("R2-1 with real case-sensitive folders", "case sensitivity can't be switched on here")

# ---------------------------------------------------------------- R2-2. working out the started script fails closed
check("R2-2: interactive start has no script file", lg.discover_script([""])[0] == "none" and lg.discover_script([])[0] == "none")
check("R2-2: python -c / -m / stdin have no script file",
      all(lg.discover_script([a, "x"])[0] == "none" for a in ("-c", "-m", "-")))
here_cwd = str(BASE)
check("R2-2: a relative script path is made absolute against the folder current at start",
      lg.discover_script(["terminal.py"], getcwd=lambda: here_cwd) == ("file", os.path.join(here_cwd, "terminal.py")))
check("R2-2: a missing script path is still reported, never dropped",
      lg.discover_script([str(BASE / "no_such.py")]) == ("file", str(BASE / "no_such.py")))
def broken_cwd(): raise PermissionError(13, "synthetic")
check("R2-2: the current folder can't be read -> 'error', not 'no script'",
      lg.discover_script(["terminal.py"], getcwd=broken_cwd)[0] == "error")
check("R2-2: a non-text program name -> 'error'", lg.discover_script([None])[0] == "error")
check("R2-2: the real probe reports this test script as the started file",
      lg.SystemProbe().started == ("file", os.path.abspath(sys.argv[0])))

class Started(Fake):
    """Uses the REAL invoked-path discovery (SystemProbe.invoked_paths) with an injected start."""
    def __init__(self, started, module_file, **kw):
        super().__init__(**kw)
        self.started, self.module_file = started, str(module_file)
    invoked_paths = lg.SystemProbe.invoked_paths
d = live_folder("r22/live")
mod = d / "live_guard.py"; mod.write_text("# synthetic\n")
script = d / "terminal.py"; script.write_text("# synthetic\n")
check("R2-2 control: valid marker, real discovery, plain started script -> LIVE",
      kind(d, Started(("file", str(script)), mod)) == lg.LIVE, why(d, Started(("file", str(script)), mod)))
check("R2-2 control: no script file (interactive / -c / -m) -> LIVE (the module itself is still checked)",
      kind(d, Started(("none", "x"), mod)) == lg.LIVE)
p_ = Started(("error", "synthetic discovery failure"), mod)
check("R2-2: discovery failed -> UNKNOWN, never LIVE", kind(d, p_) == lg.UNKNOWN and "worked out" in why(d, p_), why(d, p_))
p_ = Started(("file", str(script)), mod, faults=[script])
check("R2-2: the started script can't be inspected -> UNKNOWN (not silently dropped)",
      kind(d, p_) == lg.UNKNOWN and "inspected" in why(d, p_), why(d, p_))
p_ = Started(("file", str(script)), mod, faults=[script.parent.parent])
check("R2-2: a folder above the started script can't be inspected -> UNKNOWN", kind(d, p_) == lg.UNKNOWN, why(d, p_))
p_ = Started(("file", str(d / "missing.py")), mod)
check("R2-2: the started script is missing -> UNKNOWN", kind(d, p_) == lg.UNKNOWN and "found" in why(d, p_), why(d, p_))
p_ = Started(("file", str(script)), d / "missing_module.py")
check("R2-2: this module's own file is missing -> UNKNOWN", kind(d, p_) == lg.UNKNOWN)
p_ = Started(("odd", "x"), mod)
check("R2-2: unexpected start information -> UNKNOWN", kind(d, p_) == lg.UNKNOWN)
class Raises(Fake):
    def invoked_paths(self): raise PermissionError(13, "synthetic")
check("R2-2: any error while listing invoked paths -> UNKNOWN", kind(d, Raises()) == lg.UNKNOWN)
lt = folder("r22/link_target"); (lt / "terminal.py").write_text("# synthetic\n")
how = make_link(BASE / "r22" / "via", lt)
if how:
    p_ = Started(("file", str(BASE / "r22" / "via" / "terminal.py")), mod)
    check(f"R2-2: started script reached through a {how} (real discovery) -> UNKNOWN",
          kind(d, p_) == lg.UNKNOWN and "redirect" in why(d, p_), why(d, p_))
else:
    skip("R2-2 started script through a link", "neither a symlink nor a junction can be created here")
if sys.platform == "win32":
    ok = mklink_j(BASE / "r22" / "via_j", lt)
    real_check("junction", "mklink /J creates a junction to the started script's folder", ok)
    if ok:
        p_ = Started(("file", str(BASE / "r22" / "via_j" / "terminal.py")), mod)
        real_check("junction", "R2-2: started script reached through the junction (real discovery) -> UNKNOWN",
                   kind(d, p_) == lg.UNKNOWN and "redirect" in why(d, p_), why(d, p_))

# ---------------------------------------------------------------- 9. no leaks, standard library only
# ---------------------------------------------------------------- OneDrive from the Windows registry (fake registry)
class FakeReg:
    """A synthetic winreg: HKCU\\Software\\Microsoft\\OneDrive\\Accounts with the given account subkeys. Records every
    call so the tests can check it only ever opens keys read-only and only asks for "UserFolder"."""
    HKEY_CURRENT_USER, KEY_READ, REG_SZ, REG_EXPAND_SZ, REG_DWORD, REG_BINARY = "HKCU", 0x20019, 1, 2, 4, 3

    class Key:
        def __init__(self, name): self.name = name
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def __init__(self, accounts=None, open_error=None, list_error=None, sub_error=(), query_error=(), env=None):
        self.accounts, self.open_error, self.list_error = accounts, open_error, list_error
        self.sub_error, self.query_error, self.env, self.calls = set(sub_error), set(query_error), dict(env or {}), []

    def OpenKey(self, key, sub, reserved=0, access=0):
        self.calls.append(("open", sub, access))
        if key == self.HKEY_CURRENT_USER:
            if self.open_error:
                raise self.open_error
            if self.accounts is None or sub != lg.ONEDRIVE_ACCOUNTS:
                raise FileNotFoundError(2, "synthetic: no such key")
            return self.Key("accounts")
        if sub in self.sub_error:
            raise PermissionError(5, "synthetic: access denied")
        return self.Key(sub)

    def QueryInfoKey(self, k):
        self.calls.append(("info", k.name))
        if self.list_error:
            raise self.list_error
        return (len(self.accounts), 0, 0)

    def EnumKey(self, k, i):
        self.calls.append(("enum", i))
        return list(self.accounts)[i]

    def QueryValueEx(self, k, name):
        self.calls.append(("query", k.name, name))
        if k.name in self.query_error:
            raise PermissionError(5, "synthetic: access denied")
        values = self.accounts[k.name]
        if name not in values:
            raise FileNotFoundError(2, "synthetic: no such value")
        return values[name]

    def ExpandEnvironmentStrings(self, s):
        for k, v in self.env.items():
            s = s.replace(f"%{k}%", v)
        return s


def od_read(reg, platform="win32"):
    try:
        return ("ok", lg.registry_onedrive_folders(reg, platform=platform))
    except lg.InspectionError as e:
        return ("error", str(e))


od1, od2 = folder("od/personal"), folder("od/business")
SZ, EXP = FakeReg.REG_SZ, FakeReg.REG_EXPAND_SZ
reg = FakeReg({"Personal": {"UserFolder": (str(od1), SZ)}})
check("OneDrive registry: off Windows the registry is not touched -> []", od_read(reg, "linux") == ("ok", []) and not reg.calls)
check("OneDrive registry: no Accounts key -> [] (OneDrive not set up)", od_read(FakeReg(None)) == ("ok", []))
for n, kw in {"access denied": dict(open_error=PermissionError(5, "x")), "another error": dict(open_error=OSError(1, "x"))}.items():
    check(f"OneDrive registry: Accounts key can't be opened ({n}) -> error", od_read(FakeReg({}, **kw))[0] == "error")
check("OneDrive registry: Accounts key can't be listed -> error", od_read(FakeReg({"A": {}}, list_error=OSError(1, "x")))[0] == "error")
reg = FakeReg({"Personal": {"UserFolder": (str(od1), SZ)}, "Business1": {"UserFolder": (str(od2), SZ)}})
check("OneDrive registry: every account's UserFolder is found", od_read(reg) == ("ok", [str(od1), str(od2)]), od_read(reg))
check("OneDrive registry: keys are opened read-only and only UserFolder is read",
      all(c[2] == FakeReg.KEY_READ for c in reg.calls if c[0] == "open") and {c[2] for c in reg.calls if c[0] == "query"} == {"UserFolder"})
reg = FakeReg({"Old": {"Other": ("x", SZ)}, "Personal": {"UserFolder": (str(od1), SZ)}})
check("OneDrive registry: an account without UserFolder adds no folder (not an error)", od_read(reg) == ("ok", [str(od1)]))
for n, v in {"empty": "", "whitespace": "  \t "}.items():
    check(f"OneDrive registry: a {n} UserFolder is treated like no value", od_read(FakeReg({"A": {"UserFolder": (v, SZ)}})) == ("ok", []))
for n, v in {"REG_DWORD": (1, FakeReg.REG_DWORD), "REG_BINARY": (b"C:\\x", FakeReg.REG_BINARY)}.items():
    check(f"OneDrive registry: UserFolder of the wrong type ({n}) -> error", od_read(FakeReg({"A": {"UserFolder": v}}))[0] == "error")
check("OneDrive registry: a relative UserFolder -> error", od_read(FakeReg({"A": {"UserFolder": ("OneDrive", SZ)}}))[0] == "error")
check("OneDrive registry: an unexpanded %VAR% -> error", od_read(FakeReg({"A": {"UserFolder": ("%NOPE%" + os.sep + "OneDrive", EXP)}}))[0] == "error")
reg = FakeReg({"A": {"UserFolder": ("%ODBASE%" + os.sep + "personal", EXP)}}, env={"ODBASE": str(od1.parent)})
check("OneDrive registry: REG_EXPAND_SZ is expanded", od_read(reg) == ("ok", [str(od1)]), od_read(reg))
check("OneDrive registry: an account subkey can't be opened -> error",
      od_read(FakeReg({"A": {"UserFolder": (str(od1), SZ)}}, sub_error=["A"]))[0] == "error")
check("OneDrive registry: reading UserFolder fails (not 'not found') -> error",
      od_read(FakeReg({"A": {"UserFolder": (str(od1), SZ)}}, query_error=["A"]))[0] == "error")


class RegProbe(Fake):
    """The real onedrive_dirs() (environment + home + registry) over a fake registry."""
    def __init__(self, reg, **kw):
        super().__init__(**kw)
        self._reg = reg
    def registry_onedrive_folders(self): return lg.registry_onedrive_folders(self._reg, platform="win32")
    def onedrive_dirs(self): return lg.SystemProbe.onedrive_dirs(self)


only_reg = FakeReg({"Personal": {"UserFolder": (str(od1), SZ)}})
check("OneDrive: found from the registry with no OneDrive environment variables", str(od1) in RegProbe(only_reg, env={}).onedrive_dirs())
dirs = RegProbe(only_reg, env={"OneDrive": str(od2)}).onedrive_dirs()
check("OneDrive: found from the registry when the environment variable points elsewhere", str(od1) in dirs and str(od2) in dirs, dirs)
dirs = RegProbe(only_reg, env={"OneDrive": str(od1), "OneDriveConsumer": str(od1)}).onedrive_dirs()
check("OneDrive: the same folder from several sources is kept once", [os.path.normcase(x) for x in dirs].count(os.path.normcase(str(od1))) == 1, dirs)
probs = lg.destination_problems(od1 / "backup.zip", probe=RegProbe(only_reg, env={}))
check("OneDrive: a destination inside a registry-only OneDrive folder is refused", "inside OneDrive" in probs, probs)
(od1 / "runner_temp").mkdir()
probs = _isolation.root_problems(str(od1 / "runner_temp"), str(od1), lg, probe=RegProbe(only_reg, env={}))
check("OneDrive: a synthetic test root inside a registry-only OneDrive folder is refused", "inside OneDrive" in probs, probs)
bad_reg = FakeReg({}, open_error=PermissionError(5, "x"))
probs = lg.destination_problems(BASE / "c3", probe=RegProbe(bad_reg, env={}))
check("OneDrive: registry unreadable -> destinations refused", any("OneDrive" in x for x in probs), probs)
d = live_folder("od_live")
check("OneDrive: registry unreadable -> identity UNKNOWN (control: readable empty registry -> LIVE)",
      kind(d, RegProbe(bad_reg)) == lg.UNKNOWN and kind(d, RegProbe(FakeReg(None))) == lg.LIVE, why(d, RegProbe(bad_reg)))
if sys.platform == "win32":
    real = od_read(None)
    real_check("win32", "OneDrive registry: the real read on this machine completes without an error", real[0] == "ok", real)
else:
    check("OneDrive registry: the real read off Windows returns [] without touching a registry", od_read(None, platform=None) == ("ok", []))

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
print(f"\n{sum(R)}/{len(R)} passed | real: junction {COUNT['junction']}, win32 {COUNT['win32']}, "
      f"case-fs {COUNT['casefs']} | skipped {COUNT['skipped']}")
raise SystemExit(0 if all(R) else 1)
