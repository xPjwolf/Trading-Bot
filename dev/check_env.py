"""Checks the development Python environment (development only: dev/ is never deployed to the live folder).

    .venv\\Scripts\\python.exe dev\\check_env.py                 # local: folder + isolation + packages
    .venv\\Scripts\\python.exe dev\\check_env.py --inventory dev\\inventory-windows-py313.txt
    python dev/check_env.py --ci                               # GitHub Actions (the runner is throwaway)
    python dev/check_env.py --paths-only                       # folder checks only (before .venv exists)

What it checks (every failure is a PROBLEM and exit code 1; nothing is only a warning unless said so):
  1. Python is 3.13 (what the live terminal runs).
  2. The folder: not the live folder (path, LIVE_INSTANCE marker, or a key file present - existence only, never
     opened), not inside OneDrive, and neither the folder, any parent, nor .venv is a junction / symlink or
     resolves to somewhere else.
  3. Locally: it really is the repo's own .venv, the user's shared site-packages are off, and no environment
     variable (PYTHONPATH, PIP_TARGET, ...) can send imports or installs elsewhere.
  4. Packages, platform-aware: starting from requirements.txt it follows each installed package's declared
     requirements, with their platform markers evaluated for THIS machine, to get the package tree. Then:
       - every package in the tree is installed, pinned in constraints.txt, and at exactly the pinned version;
       - nothing else is installed (except pip);
       - every pin outside the tree carries a platform marker that is false here (e.g. tzdata is Windows-only);
         otherwise it is a stale pin.
     So Windows and Linux may install different sets, but each must be complete and fully pinned.
It only reads; with --inventory it writes the resolved package list (no personal paths) to that file.
"""
import argparse
import os
import platform
import re
import site
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = Path(r"C:\Users\pwolf\Downloads\cmd")
TOOLING = {"pip"}                     # installed by venv / setup-python itself, not by requirements.txt
OVERRIDES = ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP", "PIP_TARGET", "PIP_PREFIX",
             "PIP_USER", "PIP_ROOT", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_BREAK_SYSTEM_PACKAGES")


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _same(a, b):
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _under(child, parent):
    c = os.path.normcase(os.path.abspath(str(child))).rstrip("\\/") + os.sep
    p = os.path.normcase(os.path.abspath(str(parent))).rstrip("\\/") + os.sep
    return c.startswith(p)


def _requirement_lines(path):
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            yield line


# ---------------- folder checks (standard library only: they run before any package is installed) ----------------

def onedrive_dirs():
    out = [os.environ.get(k) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    try:
        out += [str(p) for p in Path.home().glob("OneDrive*") if p.is_dir()]
    except OSError:
        pass
    return [Path(p) for p in out if p]


def _redirected(p):
    """True if p is a symlink or a Windows junction (or any other reparse point Python reports as a link)."""
    try:
        if p.is_symlink():
            return True
        if hasattr(p, "is_junction") and p.is_junction():
            return True
    except OSError:
        return True                                   # can't even inspect it: treat as unsafe
    return False


def path_problems(root, live_dir=LIVE_DIR, onedrive=(), check_venv=True):
    """Problems with the folder the tools run in. Pure function of the paths given (tests use temp folders)."""
    root = Path(os.path.abspath(str(root)))
    problems = []
    if _same(root, live_dir) or _under(root, live_dir):
        problems.append(f"{root} is (inside) the LIVE folder - development tools must not run there")
    if (root / "LIVE_INSTANCE").exists() or (root / "coinalyze_key.txt").exists():
        problems.append(f"{root} looks like a live copy (LIVE_INSTANCE marker or key file present)")
    for od in onedrive:
        if _same(root, od) or _under(root, od):
            problems.append(f"{root} is inside OneDrive ({od}) - it would sync the environment to the cloud")
    for p in [root, *root.parents]:
        if _redirected(p):
            problems.append(f"{p} is a junction or symlink - the DEV folder must be a plain folder")
    real = os.path.realpath(str(root))
    if not _same(real, root):
        problems.append(f"{root} actually resolves to {real} (redirected folder)")
    venv = root / ".venv"
    if check_venv and (venv.exists() or venv.is_symlink()):
        if _redirected(venv):
            problems.append(f"{venv} is a junction or symlink - .venv must be a plain folder inside DEV")
        elif not _same(os.path.realpath(str(venv)), venv):
            problems.append(f"{venv} actually resolves to {os.path.realpath(str(venv))}")
    return problems


# ---------------- package checks ----------------

def read_pins(path):
    """{normalized name: (version, marker or None)} from constraints.txt."""
    from packaging.requirements import Requirement
    pins = {}
    for line in _requirement_lines(path):
        r = Requirement(line)
        spec = [s for s in r.specifier]
        if len(spec) != 1 or spec[0].operator != "==":
            raise ValueError(f"constraints.txt: '{line}' must pin one exact version (==)")
        pins[norm(r.name)] = (spec[0].version, r.marker)
    return pins


def read_roots(path):
    from packaging.requirements import Requirement
    return [norm(Requirement(line).name) for line in _requirement_lines(path)]


def installed_dists():
    """{normalized name: (display name, version, [requirement strings])} for this interpreter."""
    out = {}
    for d in metadata.distributions():
        name = d.metadata["Name"]
        if name:
            out[norm(name)] = (name, d.version, list(d.requires or []))
    return out


def requirement_tree(roots, dists, env):
    """Names needed on this platform: the roots plus, recursively, every declared requirement whose marker is true
    for env (extras are not requested). A needed package that isn't installed is still part of the tree."""
    from packaging.requirements import Requirement
    tree, todo = set(), list(roots)
    while todo:
        name = todo.pop()
        if name in tree:
            continue
        tree.add(name)
        for req in (dists.get(name, (None, None, []))[2]):
            r = Requirement(req)
            if r.marker is None or r.marker.evaluate(dict(env, extra="")):
                todo.append(norm(r.name))
    return tree


def package_problems(pins, dists, tree, env, tooling=TOOLING):
    problems, notes = [], []
    for name in sorted(tree):
        pin = pins.get(name)
        have = dists.get(name)
        if have is None:
            problems.append(f"{name} is required on this platform but not installed")
        if pin is None:
            problems.append(f"{name} is required on this platform but has no pin in constraints.txt")
        elif pin[1] is not None and not pin[1].evaluate(dict(env, extra="")):
            problems.append(f"{name} is required here but its pin's marker ({pin[1]}) says not on this platform")
        if have is not None and pin is not None and have[1] != pin[0]:
            problems.append(f"{have[0]} {have[1]} installed, constraints.txt pins {pin[0]}")
    for name in sorted(set(dists) - tree - set(tooling)):
        problems.append(f"{dists[name][0]}=={dists[name][1]} is installed but nothing in requirements.txt needs it here")
    for name in sorted(set(pins) - tree):
        marker = pins[name][1]
        if marker is not None and not marker.evaluate(dict(env, extra="")):
            notes.append(f"{name} pinned for other platforms only ({marker})")
        else:
            problems.append(f"{name} is pinned but not needed on this platform and has no platform marker (stale pin?)")
    return problems, notes


# ---------------- isolation checks (local .venv) ----------------

def isolation_problems(root, warnings):
    problems = []
    venv = Path(root) / ".venv"
    if sys.prefix == sys.base_prefix:
        problems.append("not running inside a virtual environment")
    if not _same(Path(sys.prefix).resolve(), venv.resolve()):
        problems.append(f"interpreter belongs to {sys.prefix}, not {venv}")
    if site.ENABLE_USER_SITE:
        problems.append("the user's shared site-packages are switched on (would mix in live's packages)")
    user_site = site.getusersitepackages() if hasattr(site, "getusersitepackages") else ""
    if user_site and any(p and _same(p, user_site) for p in sys.path):
        problems.append(f"user site-packages on the import path: {user_site}")
    for p in sys.path:
        if p and "site-packages" in p and not _under(p, venv):
            problems.append(f"site-packages outside .venv on the import path: {p}")
    for v in OVERRIDES:
        val = os.environ.get(v)
        if not val:
            continue
        # The Microsoft Store Python sets PYTHONUSERBASE itself, inside every process it starts, to its own
        # package folder. Harmless here: a venv switches the user site off (checked above) and pip refuses --user
        # inside a venv. Any other value is a real override.
        if (v == "PYTHONUSERBASE" and not site.ENABLE_USER_SITE
                and "PythonSoftwareFoundation.Python.3.13_" in val and val.rstrip("\\/").endswith("LocalCache\\local-packages")):
            warnings.append("PYTHONUSERBASE set by the Microsoft Store Python itself; harmless: user site is off")
            continue
        problems.append(f"environment override {v} is set - unset it in this window first")
    ve = os.environ.get("VIRTUAL_ENV")
    if ve and not _same(Path(ve).resolve(), venv.resolve()):
        problems.append(f"VIRTUAL_ENV points at another environment: {ve}")
    return problems


def inventory_text(dists, notes, ci):
    lines = [f"# Resolved packages: Python {platform.python_version()} on {platform.system()} {platform.machine()}",
             f"# interpreter: {'GitHub Actions runner' if ci else 'DEV .venv'} (path omitted)"]
    lines += [f"{name}=={ver}" for _, (name, ver, _) in sorted(dists.items())]
    lines += [f"# {n}" for n in notes]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--ci", action="store_true", help="throwaway CI runner: skip the .venv isolation checks")
    ap.add_argument("--paths-only", action="store_true", help="only the folder checks (used before .venv exists)")
    ap.add_argument("--inventory", help="write the resolved package list to this file")
    a = ap.parse_args(argv)
    problems, warnings = [], []

    problems += path_problems(ROOT, onedrive=onedrive_dirs(), check_venv=not a.ci)
    if a.paths_only:
        for p in problems:
            print("PROBLEM " + p)
        print("OK: folder checks passed" if not problems else f"NOT OK: {len(problems)} folder problem(s)")
        return 1 if problems else 0

    if sys.version_info[:2] != (3, 13):
        problems.append(f"Python {platform.python_version()} - expected 3.13 (what live runs)")
    if not a.ci:
        problems += isolation_problems(ROOT, warnings)

    from packaging.markers import default_environment   # packaging is installed by the pinned set
    env = default_environment()
    pins = read_pins(ROOT / "constraints.txt")
    dists = installed_dists()
    tree = requirement_tree(read_roots(ROOT / "requirements.txt"), dists, env)
    pkg_problems, notes = package_problems(pins, dists, tree, env)
    problems += pkg_problems

    inventory = inventory_text(dists, notes, a.ci)
    print(inventory, end="")
    if a.inventory:
        Path(a.inventory).write_text(inventory, encoding="utf-8", newline="\n")
    for w in warnings:
        print("WARNING " + w)
    for p in problems:
        print("PROBLEM " + p)
    applied = sum(1 for k in tree if k in pins)
    print(f"{'OK' if not problems else 'NOT OK'}: {len(tree)} packages needed on this platform, {applied} pinned and "
          f"checked, {len(notes)} pin(s) for other platforms, {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
