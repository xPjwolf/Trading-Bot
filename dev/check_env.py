"""Checks the development Python environment (development only: dev/ is never deployed to the live folder).

    .venv\\Scripts\\python.exe dev\\check_env.py                 # local: isolation + pins, prints the package list
    python dev/check_env.py --ci --inventory out.txt          # GitHub Actions: pins only (the runner is throwaway)

What it checks:
  1. Python is 3.13 (what the live terminal runs).
  2. Locally: it really is the repo's own .venv, the user's shared site-packages are switched off, and no
     environment variable (PYTHONPATH, PIP_TARGET, ...) could send imports or installs somewhere else.
  3. The folder isn't the live folder (path, LIVE_INSTANCE marker, or a key file present - only checked for
     existence, never opened).
  4. Every installed package listed in constraints.txt has exactly the pinned version. Packages installed but
     not pinned are listed as warnings (platform-specific extras), pins not installed are listed as "not needed
     on this platform". Windows and Linux lists are allowed to differ.
It only reads; with --inventory it writes the resolved package list to that file.
Exit code 0 = all good, 1 = a problem (each one is printed).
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
OVERRIDES = ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONSTARTUP", "PIP_TARGET", "PIP_PREFIX",
             "PIP_USER", "PIP_ROOT", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_BREAK_SYSTEM_PACKAGES")


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def read_pins(path):
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, _, ver = line.partition("==")
            pins[norm(name)] = ver.strip()
    return pins


def installed():
    out = {}
    for d in metadata.distributions():
        name = d.metadata["Name"]
        if name:
            out[norm(name)] = (name, d.version)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--ci", action="store_true", help="throwaway CI runner: skip the .venv isolation checks")
    ap.add_argument("--inventory", help="write the resolved package list to this file")
    a = ap.parse_args(argv)
    errors, warnings, unpinned = [], [], []

    if sys.version_info[:2] != (3, 13):
        errors.append(f"Python {platform.python_version()} - expected 3.13 (what live runs)")

    here = os.path.normcase(str(ROOT))
    if here == os.path.normcase(str(LIVE_DIR)) or (ROOT / "LIVE_INSTANCE").exists() or (ROOT / "coinalyze_key.txt").exists():
        errors.append(f"{ROOT} looks like the LIVE folder - development tools must not run there")

    if not a.ci:
        venv = ROOT / ".venv"
        if sys.prefix == sys.base_prefix:
            errors.append("not running inside a virtual environment")
        if os.path.normcase(str(Path(sys.prefix).resolve())) != os.path.normcase(str(venv.resolve())):
            errors.append(f"interpreter belongs to {sys.prefix}, not {venv}")
        if site.ENABLE_USER_SITE:
            errors.append("the user's shared site-packages are switched on (would mix in live's packages)")
        user_site = site.getusersitepackages() if hasattr(site, "getusersitepackages") else ""
        if user_site and any(os.path.normcase(p) == os.path.normcase(user_site) for p in sys.path):
            errors.append(f"user site-packages on the import path: {user_site}")
        for p in sys.path:
            if p and "site-packages" in p and not os.path.normcase(p).startswith(os.path.normcase(str(venv))):
                errors.append(f"site-packages outside .venv on the import path: {p}")
        for v in OVERRIDES:
            val = os.environ.get(v)
            if not val:
                continue
            # The Microsoft Store Python sets PYTHONUSERBASE itself, inside every process it starts, to its own
            # package folder. It is harmless here because a venv switches the user site off (checked above) and
            # pip refuses --user installs inside a venv. Anything else is a real override.
            if (v == "PYTHONUSERBASE" and not site.ENABLE_USER_SITE
                    and "PythonSoftwareFoundation.Python.3.13_" in val and val.rstrip("\\/").endswith("LocalCache\\local-packages")):
                warnings.append(f"PYTHONUSERBASE set by the Microsoft Store Python itself ({val}); harmless: user site is off")
                continue
            errors.append(f"environment override {v} is set - unset it in this window first")
        ve = os.environ.get("VIRTUAL_ENV")
        if ve and os.path.normcase(str(Path(ve).resolve())) != os.path.normcase(str(venv.resolve())):
            errors.append(f"VIRTUAL_ENV points at another environment: {ve}")

    pins = read_pins(ROOT / "constraints.txt")
    have = installed()
    for key, (name, ver) in sorted(have.items()):
        if key == "pip":
            continue
        if key in pins:
            if pins[key] != ver:
                errors.append(f"{name} {ver} installed, constraints.txt pins {pins[key]}")
        else:
            unpinned.append(name)
            warnings.append(f"{name}=={ver} installed but not pinned (platform-specific extra?)")
    missing = sorted(k for k in pins if k not in have)

    lines = [f"# Resolved packages: Python {platform.python_version()} on {platform.system()} {platform.machine()}",
             f"# interpreter: {'(CI runner)' if a.ci else sys.executable}"]
    lines += [f"{name}=={ver}" for _, (name, ver) in sorted(have.items())]
    if missing:
        lines.append("# pinned but not needed on this platform: " + ", ".join(missing))
    inventory = "\n".join(lines) + "\n"
    print(inventory, end="")
    if a.inventory:
        Path(a.inventory).write_text(inventory, encoding="utf-8")

    for w in warnings:
        print("WARNING " + w)
    for e in errors:
        print("PROBLEM " + e)
    pinned_ok = sum(1 for k in pins if k in have and have[k][1] == pins[k])
    print(f"{'OK' if not errors else 'NOT OK'}: {pinned_ok}/{len(pins)} pins installed and matching, "
          f"{len(unpinned)} unpinned, {len(missing)} not needed here, {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
