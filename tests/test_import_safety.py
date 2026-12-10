"""Importing the terminal's code has no side effects (Phase 7, PR B1). Every top-level module is imported from a
code-only copy inside the synthetic root, in a real guarded child process, with an audit recorder: no new threads,
sockets, program starts or file writes may happen at import, and the modules' path constants must stay in the code
folder. A missing package for fetch_candles / record_orderbook / backtest must raise ImportError with a plain
message and start nothing (the old automatic "pip install" is gone)."""
import _isolation; _isolation.ensure_active()  # noqa: E702,I001  (test guard: must stay the first statement)
import json, os, shutil, subprocess, tempfile
from pathlib import Path

ISO = _isolation
REPO = Path(ISO.REPO)
R = []


def check(n, c, i=""):
    R.append(bool(c))
    print(("PASS " if c else "FAIL ") + n, i)


PROBE = r'''
import importlib, json, os, pathlib, sys, sysconfig, threading
out, mode = sys.argv[1], sys.argv[2]
P = sysconfig.get_paths()
STDLIB = os.path.normcase(os.path.realpath(P["stdlib"]))
LIBS = {os.path.normcase(os.path.realpath(P[k])) for k in ("purelib", "platlib")}
ME = os.path.normcase(os.path.realpath(__file__))
def origin():
    """Where the event came from: the innermost frame that is an installed package or project code (the standard
    library, frozen import machinery and this probe are skipped). site-packages sits inside the stdlib folder on
    some installs, so it is checked first."""
    f = sys._getframe(2)
    while f is not None:
        fn = f.f_code.co_filename
        if not fn.startswith("<"):
            real = os.path.normcase(os.path.realpath(fn))
            if any(real.startswith(d + os.sep) for d in LIBS):
                return real.replace(os.sep, "/")
            if not real.startswith(STDLIB + os.sep) and real != ME:
                return real.replace(os.sep, "/")
        f = f.f_back
    return "?"
code = os.path.dirname(os.path.abspath(__file__))
EVENTS = []
INFO = ("socket.gethostname",)      # a local name lookup, no socket and no traffic: reported, not counted
WATCH = ("subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "socket.", "os.mkdir",
         "os.rename", "os.remove", "os.rmdir", "os.symlink", "os.link", "os.truncate", "shutil.", "_winapi.CreateProcess")
W = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
def rec(ev, args):
    if ev == "open":
        a = tuple(args) + (None, None, None)
        if (isinstance(a[1], str) and any(c in a[1] for c in "wax+")) or (isinstance(a[2], int) and a[2] & W):
            EVENTS.append(["open-write", str(a[0]), origin()])
    elif ev in INFO:
        EVENTS.append(["info:" + ev, "", origin()])
    elif ev.startswith(WATCH):
        EVENTS.append([ev, repr(args[1:] if ev.startswith("socket.") else args)[:200], origin()])
sys.addaudithook(rec)
res = {}
if mode == "all":
    for name in sys.argv[3:]:
        before = set(threading.enumerate())
        del EVENTS[:]
        err, m = None, None
        try:
            m = importlib.import_module(name)
        except BaseException as e:
            err = f"{type(e).__name__}: {e}"
        events = list(EVENTS)
        threads = [t.name for t in threading.enumerate() if t not in before]
        paths = {k: str(v) for k, v in vars(m).items() if m and k.isupper() and isinstance(v, pathlib.PurePath)
                 and v.is_absolute()} if m else {}
        res[name] = {"error": err, "events": events, "threads": threads, "paths": paths,
                     "file": getattr(m, "__file__", None)}
else:
    name, blocked = sys.argv[3], sys.argv[4]
    class Block:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] == blocked:
                raise ImportError(f"No module named {blocked!r} (simulated)", name=blocked)
            return None
    sys.meta_path.insert(0, Block())
    del EVENTS[:]
    try:
        importlib.import_module(name)
        res = {"error_type": None, "message": ""}
    except BaseException as e:
        res = {"error_type": type(e).__name__, "message": str(e)}
    res["events"] = list(EVENTS)
with open(out, "w", encoding="utf-8") as f:
    json.dump(res, f)
'''

WORK = Path(tempfile.mkdtemp(prefix="import_safety_"))
CODE = WORK / "code"
CODE.mkdir()
mods = sorted(p.stem for p in REPO.glob("*.py"))
for p in REPO.glob("*.py"):
    shutil.copy2(p, CODE / p.name)
check("code-only copy inside the synthetic root (no data/, no key files)",
      ISO._inside(str(CODE), ISO._STATE["root"]) and not (CODE / "data").exists() and not ISO.key_files_in(str(CODE)),
      len(mods))
probe = CODE / "_import_probe.py"
probe.write_text(PROBE, encoding="utf-8")
out = WORK / "all.json"
r = subprocess.run(ISO.python_child_argv(probe, out, "all", *mods), capture_output=True, text=True, timeout=900)
res = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
check("the import probe ran as a guarded child and reported every module", r.returncode == 0 and set(res) == set(mods),
      (r.returncode, r.stderr[-400:]))
code_real = os.path.realpath(CODE)


def known_library_probe(e):
    """The one import-time socket allowed, because it isn't project code and goes nowhere: urllib3 (pulled in via
    ccxt/requests) checks IPv6 support by creating a socket and binding it to ::1 port 0, then closing it."""
    return e[2].endswith("/urllib3/util/connection.py") and (
        (e[0] == "socket.__new__") or (e[0] == "socket.bind" and e[1] in ("(('::1', 0),)", "(('::1', 0, 0, 0),)")))


library = []
for m in mods:
    x = res.get(m) or {}
    evs = [e for e in x.get("events") or [] if not known_library_probe(e) and not e[0].startswith("info:")]
    library += [e for e in x.get("events") or [] if known_library_probe(e) or e[0].startswith("info:")]
    check(f"import {m}: no error, no new thread, socket, program start or write",
          x and not x["error"] and not evs and not x["threads"], {"error": x.get("error"), "events": evs,
                                                                  "threads": x.get("threads")})
    bad = {k: v for k, v in (x.get("paths") or {}).items() if not ISO._inside(os.path.realpath(v), code_real)}
    check(f"import {m}: loaded from the code copy and its path constants stay in the code folder",
          x and x.get("file") and ISO._inside(os.path.realpath(x["file"]), code_real) and not bad, bad)
for e in library:
    print(f"INFO allowed at import (not counted): {e[0]} {e[1]} from {e[2].rsplit('/', 3)[-3:]}")
for mod, blocked in (("fetch_candles", "ccxt"), ("record_orderbook", "ccxt"), ("backtest", "pandas")):
    o = WORK / f"missing_{mod}.json"
    r = subprocess.run(ISO.python_child_argv(probe, o, "missing", mod, blocked), capture_output=True, text=True,
                       timeout=300)
    x = json.loads(o.read_text(encoding="utf-8")) if o.exists() else {}
    check(f"{mod} with {blocked} missing: ImportError with a plain 'not installed' message",
          r.returncode == 0 and x.get("error_type") == "ImportError" and "not installed" in x.get("message", ""),
          (r.returncode, x, r.stderr[-300:]))
    check(f"{mod} with {blocked} missing: nothing was started or written (no pip, no subprocess)",
          x and not x.get("events") and "pip" not in json.dumps(x.get("events")), x.get("events"))
    src = (REPO / f"{mod}.py").read_text(encoding="utf-8")
    check(f"{mod}.py contains no automatic install (no subprocess import, no pip call)",
          "import subprocess" not in src and '"pip", "install"' not in src)
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
