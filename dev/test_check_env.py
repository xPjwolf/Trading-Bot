"""Checks for dev/check_env.py's safeguards, with synthetic package lists and throwaway folders only
(development only: dev/ is never deployed). Run by GitHub Actions on Linux and Windows:

    python dev/test_check_env.py

Covers the four review findings on PR #2:
  C1 an installed package nothing needs, or a needed package without a pin, is a failure (not a warning);
  C2 needed packages are worked out per platform from the requirement tree (markers evaluated), and every
     needed package must be installed at its pin; a pin not needed here must carry a false platform marker;
  C3 a DEV folder that is, or sits under, a junction/symlink, inside OneDrive or inside the live folder is refused;
  C4 the inventory contains no personal or absolute paths.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from packaging.markers import default_environment

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_env as E  # noqa: E402

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, '' if c else i)

LINUX = dict(default_environment(), sys_platform="linux", platform_system="Linux")
WIN = dict(default_environment(), sys_platform="win32", platform_system="Windows")


def dists(**pkgs):
    """name=(version, [requirement strings]) -> the shape installed_dists() returns."""
    return {E.norm(k): (k, v[0], v[1]) for k, v in pkgs.items()}


def pins_from(text):
    p = Path(tempfile.mkdtemp(prefix="pins_")) / "constraints.txt"
    p.write_text(text, encoding="utf-8")
    return E.read_pins(p)


PINS = pins_from('app==1.0\nlib==2.0\nwinonly==3.0 ; sys_platform == "win32"\n')
GOOD = dists(app=("1.0", ['lib>=1', 'winonly; sys_platform == "win32"']), lib=("2.0", []), pip=("26.1", []))
GOOD_WIN = dict(GOOD, **dists(winonly=("3.0", [])))

# ---------- C2: platform-aware requirement tree ----------
t_lin = E.requirement_tree(["app"], GOOD, LINUX)
t_win = E.requirement_tree(["app"], GOOD_WIN, WIN)
check("C2 tree on Linux skips the Windows-only package", t_lin == {"app", "lib"}, t_lin)
check("C2 tree on Windows includes it", t_win == {"app", "lib", "winonly"}, t_win)
p, notes = E.package_problems(PINS, GOOD, t_lin, LINUX)
check("C2 complete Linux set passes; the Windows-only pin is only a note", p == [] and len(notes) == 1, (p, notes))
p, _ = E.package_problems(PINS, GOOD_WIN, t_win, WIN)
check("C2 complete Windows set passes", p == [], p)
p, _ = E.package_problems(PINS, GOOD, E.requirement_tree(["app"], GOOD, WIN), WIN)
check("C2 a needed package that is missing fails", any("winonly is required" in x and "not installed" in x for x in p), p)
p, _ = E.package_problems(pins_from("app==1.0\nlib==2.0\nold==9.9\n"), GOOD, t_lin, LINUX)
check("C2 a stale pin (not needed, no platform marker) fails", any("old is pinned but not needed" in x for x in p), p)
p, _ = E.package_problems(pins_from('app==1.0\nlib==2.0 ; sys_platform == "win32"\n'), GOOD, t_lin, LINUX)
check("C2 a pin whose marker excludes a platform that needs it fails", any("lib is required here but its pin's marker" in x for x in p), p)
p, _ = E.package_problems(PINS, dists(app=("1.0", ["lib"]), lib=("2.1", [])), t_lin, LINUX)
check("C2 a version different from the pin fails", any("lib 2.1 installed, constraints.txt pins 2.0" in x for x in p), p)
try:
    pins_from("app>=1.0\n"); ok = False
except ValueError:
    ok = True
check("C2 a pin that isn't one exact version is rejected", ok)

# ---------- C1: unexpected or unpinned packages fail ----------
p, _ = E.package_problems(PINS, dict(GOOD, **dists(stray=("0.1", []))), t_lin, LINUX)
check("C1 an installed package nothing needs fails (not a warning)", any("stray==0.1 is installed but nothing" in x for x in p), p)
extra_req = dists(app=("1.0", ["lib", "newdep"]), lib=("2.0", []), newdep=("5.0", []))
p, _ = E.package_problems(PINS, extra_req, E.requirement_tree(["app"], extra_req, LINUX), LINUX)
check("C1 a needed package without a pin fails", any("newdep is required on this platform but has no pin" in x for x in p), p)

# ---------- C3: redirected / unsafe folders ----------
base = Path(os.path.realpath(tempfile.mkdtemp(prefix="dev_paths_")))   # realpath: no 8.3 short names on Windows
plain = base / "Trading-Bot"; plain.mkdir()
check("C3 a plain folder passes", E.path_problems(plain, live_dir=base / "live", onedrive=[]) == [],
      E.path_problems(plain, live_dir=base / "live", onedrive=[]))


def make_link(link, target):
    if os.name == "nt":                                   # a junction needs no admin rights
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
        return r.returncode == 0
    os.symlink(target, link, target_is_directory=True)
    return True


real = base / "real"; real.mkdir()
link = base / "linked"
if make_link(link, real):
    (real / "Trading-Bot").mkdir()
    p = E.path_problems(link / "Trading-Bot", live_dir=base / "live", onedrive=[])
    check("C3 a DEV folder under a junction/symlink is refused", any("junction or symlink" in x for x in p), p)
    p = E.path_problems(link, live_dir=base / "live", onedrive=[])
    check("C3 a DEV folder that is itself a junction/symlink is refused", any("junction or symlink" in x for x in p), p)
    vroot = base / "vroot"; vroot.mkdir(); vtarget = base / "elsewhere"; vtarget.mkdir()
    make_link(vroot / ".venv", vtarget)
    p = E.path_problems(vroot, live_dir=base / "live", onedrive=[])
    check("C3 a .venv that is a junction/symlink is refused", any(".venv is a junction or symlink" in x for x in p), p)
else:
    check("C3 could create a junction for the test", False, "mklink /J failed")
p = E.path_problems(base / "live" / "sub", live_dir=base / "live", onedrive=[])
check("C3 a folder inside the live folder is refused", any("LIVE folder" in x for x in p), p)
od = base / "OneDrive"; (od / "GitHub").mkdir(parents=True)
p = E.path_problems(od / "GitHub", live_dir=base / "live", onedrive=[od])
check("C3 a folder inside OneDrive is refused", any("inside OneDrive" in x for x in p), p)
(plain / "LIVE_INSTANCE").write_text("x")
p = E.path_problems(plain, live_dir=base / "live", onedrive=[])
check("C3 a folder with a LIVE_INSTANCE marker is refused", any("live copy" in x for x in p), p)
shutil.rmtree(base, ignore_errors=True)   # junctions are removed as links; their targets were inside base anyway

# ---------- C4: no personal paths in the inventory ----------
inv = E.inventory_text(E.installed_dists(), ["x pinned for other platforms only"], ci=False) + \
      E.inventory_text(E.installed_dists(), [], ci=True)
bad = [s for s in (sys.executable, sys.prefix, str(Path.home()), str(E.ROOT)) if s and s in inv]
check("C4 inventory holds no interpreter, home or repo path", not bad, bad)
check("C4 inventory holds no drive or home-style absolute path",
      not any(m in inv for m in (":\\", "/home/", "/Users/", "\\Users\\")), inv[:300])
check("C4 inventory still lists name==version lines", any(l.startswith("packaging==") for l in inv.splitlines()))

print(f"\n{sum(R)}/{len(R)} passed")
sys.exit(0 if all(R) else 1)
