"""Test isolation guard (Phase 7, PR B1). Standard library + live_guard only. NOT an entry point.

Every test runs inside a throwaway "synthetic root" folder under GitHub Actions' RUNNER_TEMP, with an audit hook
(sys.addaudithook) that refuses, inside each guarded Python process:
  - writes anywhere outside the synthetic root (the repository, the real temp folder, HOME, OneDrive, LIVE);
  - reads of key-like files (*_key.txt, *.key, *.pem, .env*, wiki.json, .openindex/, LIVE_INSTANCE, DEPLOYED_VERSION)
    and of anything in a folder that holds a LIVE_INSTANCE marker, outside the root;
  - any network traffic except to a loopback listening socket created by the same process (never ports 8765-8799);
  - any program start except four exact shapes (P1 runner -> test, P2 test -> Python child, both through
    tests/_guard/bootstrap.py; P3 read-only git; P4 Windows mklink /J inside the root), plus the Windows-only
    P5 fsutil case-sensitivity switch on a folder inside the root (used by test_live_guard).

How a test starts (fail closed at every step):
  tests/run_all.py -> activate_runner(): GitHub Actions gate, synthetic root, bootstrap fingerprint, hook, self-test,
  proof. Each test then runs as [python, tests/_guard/bootstrap.py, tests/test_x.py]; the bootstrap calls
  activate_child() BEFORE the test's code is read, and any failure there ends the process with exit 97.
  The test's first statement (via tests/_setup.py, or directly) is ensure_active(), which refuses (exit 2) if the
  process was not started that way: "python tests/test_x.py" never runs a test.

This is a safety catch inside Python processes, not an operating-system boundary: native code (pyarrow, ctypes),
programs started by allowed programs, and deliberate bypasses are outside what it can see (docs/DEV_ENV.md)."""
import ast
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import threading
import weakref

ENV = "TRADING_BOT_TEST_GUARD"
NOT_LIVE = "TRADING_BOT_NOT_LIVE"
EXIT_REFUSED = 2
EXIT_ACTIVATION = 97
TESTS = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))
REPO = os.path.dirname(TESTS)
GUARD_DIR = os.path.join(TESTS, "_guard")
BOOTSTRAP = os.path.join(GUARD_DIR, "bootstrap.py")
TOKEN_FILE = "guard-token.json"
ROOT_PREFIX = "trading-bot-tests-"
LIVE_PORTS = range(8765, 8800)                       # the terminal's own ports: never bound or reached by a test
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
KEY_NAMES = ("wiki.json", "live_instance", "deployed_version")
KEY_SUFFIXES = ("_key.txt", ".key", ".pem")
PYTHON_VARS_OK = {"PYTHONDONTWRITEBYTECODE", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONUNBUFFERED",
                  "PYTHONFAULTHANDLER", "PYTHONHASHSEED"}
GIT_READ_ONLY = {"diff", "rev-parse", "status", "ls-files", "log"}
GIT_FORBIDDEN = ("-c", "-C", "--git-dir", "--work-tree", "--exec-path", "--upload-pack", "--receive-pack",
                 "--output", "--ext-diff", "--namespace", "--super-prefix", "--config-env", "--textconv", "-o")
WEEKLY_ARGS = {"--root": True, "--week-end": True, "--quiet": False}
CMD_META = set('&|<>^"%!()\r\n')
WIN = sys.platform == "win32"
_SYSROOT = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
CMD_EXE = os.path.join(_SYSROOT, "System32", "cmd.exe")          # P4 must name exactly this path
FSUTIL_EXE = os.path.join(_SYSROOT, "System32", "fsutil.exe")    # P5 must name exactly this path
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_REPARSE = 0x400

_STATE = {"role": None}


class GuardError(Exception):
    """Activation or launch refused. The message is one plain line."""


# ---------------------------------------------------------------- refusing direct use
def refuse(msg, code=EXIT_REFUSED):
    """One line on stderr, then end the process at once (no atexit, no further module code)."""
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        sys.stderr.write(f"Refused: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


def activation_failed(reason):
    try:
        sys.stderr.write(f"test guard failed to activate: {reason}\n")
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(EXIT_ACTIVATION)


def ensure_active():
    """First statement of every test file (directly or via tests/_setup.py). Exit 2 unless this process was started
    by tests/run_all.py through tests/_guard/bootstrap.py and its guard activated; exit 97 if an activated guard
    no longer checks out."""
    if _STATE.get("role") != "child":
        refuse("tests run only through tests/run_all.py in GitHub Actions; running a test file directly is "
               "switched off (Phase 7 PR B1).")
    try:
        _STATE["policy"].verify()
    except Exception as e:
        activation_failed(f"the guard no longer checks out ({e})")


# ---------------------------------------------------------------- small path helpers
def _norm(p):
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def _inside(child, parent):
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p + os.sep) or (os.altsep is not None and c.startswith(p + os.altsep))


def _fid(p, follow=True):
    st = os.stat(p) if follow else os.lstat(p)
    if not st.st_ino:
        raise GuardError("this file system gives no file identity")
    return (st.st_dev, st.st_ino)


def _is_link(p):
    """Symlink, junction or other reparse point. Unreadable = True (fail closed). Absent = False."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _REPARSE:
        return True
    try:
        return bool(os.path.isjunction(p))
    except (AttributeError, OSError):
        return False


def _sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def proof_key(target, args=()):
    """Name of the proof file a child writes for (target, args). Known before launch, so a test can sabotage it."""
    text = os.path.normcase(os.path.realpath(str(target))) + "\0" + "\0".join(str(a) for a in args)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32] + ".ok"


def python_child_argv(target, *args):
    """The only argv shape a test may use to start a Python child (P2): through the bootstrap, no options."""
    return [sys.executable, BOOTSTRAP, os.path.abspath(str(target)), *[str(a) for a in args]]


def discover_tests(repo=None):
    """The test files run_all runs (and check_entrypoints reconciles): tests/test_*.py, sorted."""
    t = os.path.join(repo or REPO, "tests")
    return sorted(os.path.join(t, n) for n in os.listdir(t) if n.startswith("test_") and n.endswith(".py")
                  and os.path.isfile(os.path.join(t, n)))


# ---------------------------------------------------------------- entry-point classes (static, AST only)
PRE_GUARD_STDLIB = {"__future__", "collections", "copy", "datetime", "http", "io", "json", "os", "pathlib", "re",
                    "sys", "tempfile", "threading", "time", "unittest", "urllib", "warnings"}
MACRO_PATH_LINE = "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))"


def _body(tree):
    b = list(tree.body)
    if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant) and isinstance(b[0].value.value, str):
        b = b[1:]                                       # the module docstring runs nothing
    return b


def _is_import_of(stmt, name):
    return isinstance(stmt, ast.Import) and len(stmt.names) == 1 and stmt.names[0].name == name \
        and stmt.names[0].asname is None


def _is_ensure_active(stmt):
    return isinstance(stmt, ast.Expr) and ast.unparse(stmt) == "_isolation.ensure_active()"


def _stdlib_import(stmt):
    if isinstance(stmt, ast.Import):
        return all(a.name.split(".")[0] in PRE_GUARD_STDLIB for a in stmt.names)
    if isinstance(stmt, ast.ImportFrom):
        return stmt.level == 0 and (stmt.module or "").split(".")[0] in PRE_GUARD_STDLIB
    return False


def entry_class_problems(path, cls):
    """Why the file's real first statements don't match its inventory class (G, I, U, R, B, S, C, D). Empty list =
    matches. Static: the file is parsed, never run."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=name)
    except (OSError, SyntaxError, ValueError) as e:
        return [f"could not be parsed ({type(e).__name__})"]
    b = _body(tree)
    if cls == "D":
        return []
    if cls == "I" or (cls == "S" and name == "_setup.py"):
        ok = len(b) >= 2 and _is_import_of(b[0], "_isolation") and _is_ensure_active(b[1])
        return [] if ok else ["the first statement is not 'import _isolation; _isolation.ensure_active()'"]
    if cls == "U":
        return [] if b and _is_import_of(b[0], "_ui_blocked") else ["the first statement is not 'import _ui_blocked'"]
    if cls == "G":
        for i, st in enumerate(b):
            if _is_import_of(st, "_setup"):
                return []
            if _stdlib_import(st):
                continue
            if name == "test_macro_context.py" and ast.unparse(st) == MACRO_PATH_LINE:
                continue
            return [f"statement {i + 1} runs before 'import _setup' and is not an allowed standard-library import "
                    f"({ast.unparse(st)[:60]})"]
        return ["no 'import _setup' found"]
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    mods = {a.name.split(".")[0] for n in imports if isinstance(n, ast.Import) for a in n.names} | \
        {(n.module or "").split(".")[0] for n in imports if isinstance(n, ast.ImportFrom)}
    std = set(sys.stdlib_module_names)
    if cls == "S" and name == "_ui_blocked.py":
        last = ast.unparse(b[-1]) if b else ""
        ok = all(isinstance(x, (ast.Import, ast.Try, ast.Expr)) for x in b) and last == "os._exit(2)" and mods <= std
        return [] if ok else ["must only print its refusal and end with os._exit(2)"]
    if cls == "S" and name == "_isolation.py":
        top_calls = [x for x in b if isinstance(x, ast.Expr)]
        tail = ast.unparse(b[-1]) if b else ""
        ok = not top_calls and mods <= std and tail.startswith("if __name__ == '__main__':") and "refuse(" in tail
        return [] if ok else ["must run nothing at import (definitions only) and refuse a direct run"]
    if cls == "B":
        ok = mods <= std and all(isinstance(x, (ast.Import, ast.ImportFrom, ast.FunctionDef)) for x in b[:-1]) \
            and b and ast.unparse(b[-1]) == "main()"
        return [] if ok else ["must only define its steps and call main()"]
    if cls == "R":
        first = next((x for x in b if not isinstance(x, (ast.Import, ast.ImportFrom))), None)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        probs = []
        if not (isinstance(first, ast.Try) and "_isolation.py" in ast.unparse(first)):
            probs.append("the first statement is not loading tests/_isolation.py")
        if "subprocess" in mods or names & {"subprocess", "Popen", "system", "spawnv", "execv", "posix_spawn"}:
            probs.append("run_all.py starts programs other than through runner.launch()")
        before = b[:b.index(first)] if first in b else b
        if not all(isinstance(x, ast.Import) and all(a.name.split(".")[0] in std for a in x.names) for x in before):
            probs.append("something other than standard-library imports runs before the guard")
        return probs
    if cls == "C":
        first = next((x for x in b if not isinstance(x, (ast.Import, ast.ImportFrom))), None)
        ok = isinstance(first, ast.If) and ast.unparse(first.test) == "__name__ != '__main__'" and mods <= std
        return [] if ok else ["must refuse being imported before doing anything"]
    return [f"unknown class {cls!r}"]


INVENTORY = os.path.join("tests", "_guard", "inventory.md")


def load_inventory(repo=None):
    """{path: class} from the Markdown table in tests/_guard/inventory.md. A malformed or duplicate row raises."""
    out = {}
    with open(os.path.join(repo or REPO, INVENTORY), encoding="utf-8") as f:
        for line in f:
            cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("| ") else []
            if len(cells) != 3 or cells[0] in ("File", "---") or set(cells[0]) <= {"-"}:
                continue
            path, cls = cells[0], cells[1]
            if cls not in ("G", "I", "U", "R", "B", "S", "C", "D") or path in out:
                raise GuardError(f"inventory row is malformed or duplicated: {path}")
            out[path] = cls
    return out


def inventory_problems(repo=None):
    """Reconcile tests/_guard/inventory.md with the checkout: every Python file under tests/ (recursive) and
    dev/test_*.py must be listed, every entry must exist, every file's first statements must match its class, and
    every file run_all discovers must be class G or I."""
    repo = repo or REPO
    probs = []
    inv = load_inventory(repo)
    found = set()
    for d, dirs, files in os.walk(os.path.join(repo, "tests")):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for n in files:
            if n.endswith(".py"):
                found.add(os.path.relpath(os.path.join(d, n), repo).replace(os.sep, "/"))
    dev = os.path.join(repo, "dev")
    if os.path.isdir(dev):
        found |= {f"dev/{n}" for n in os.listdir(dev) if n.startswith("test_") and n.endswith(".py")}
    discovered = {os.path.relpath(p, repo).replace(os.sep, "/") for p in discover_tests(repo)}
    probs += [f"unclassified: {f}" for f in sorted((found | discovered) - set(inv))]
    probs += [f"stale inventory entry: {f}" for f in sorted(set(inv) - found)]
    for f in sorted(set(inv) & found):
        probs += [f"wrong class {inv[f]}: {f}: {p}" for p in entry_class_problems(os.path.join(repo, f), inv[f])]
    probs += [f"run_all would run a file that is not class G or I: {f}" for f in sorted(discovered)
              if inv.get(f) not in ("G", "I")]
    return probs


# ---------------------------------------------------------------- live_guard (loaded by fixed path)
def live_guard(repo=None):
    """repo/live_guard.py, loaded by its fixed path under a private name (tests that import live_guard themselves
    get their own fresh copy)."""
    import importlib.util
    path = os.path.join(repo or REPO, "live_guard.py")
    name = "_isolation_live_guard"
    mod = sys.modules.get(name)
    if mod is not None and os.path.normcase(getattr(mod, "__file__", "")) == os.path.normcase(path):
        return mod
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise GuardError("live_guard.py could not be loaded")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


# ---------------------------------------------------------------- gate (runner only)
def key_files_in(folder):
    """Names only (existence, never contents) of key-like files directly in `folder`."""
    out = []
    for n in os.listdir(folder):
        low = n.lower()
        if low.endswith(KEY_SUFFIXES) or low.startswith(".env") or low in KEY_NAMES:
            out.append(n)
    return out


def gate_problems(env, repo, lg, probe=None):
    """Why this is not a consistent GitHub Actions run of a DEV checkout. Empty list = go."""
    probs = []
    ident = lg.identity(repo, probe)
    if ident.kind != lg.DEV:
        probs.append(f"this copy is {ident.kind}, not a DEV checkout")
    try:
        if key_files_in(repo):
            probs.append("a key-like file is in the repository folder")
    except OSError:
        probs.append("the repository folder could not be listed")
    if env.get("GITHUB_ACTIONS") != "true" or env.get("CI") != "true":
        probs.append("not GitHub Actions (GITHUB_ACTIONS and CI must both be 'true')")
    ws = env.get("GITHUB_WORKSPACE") or ""
    try:
        same = bool(ws) and os.path.isabs(ws) and _norm(os.path.realpath(ws)) == _norm(os.path.realpath(repo)) \
            and _fid(ws) == _fid(repo)
    except (OSError, GuardError):
        same = False
    if not same:
        probs.append("GITHUB_WORKSPACE is not this checkout")
    rt = env.get("RUNNER_TEMP") or ""
    if not rt or not os.path.isabs(rt) or not os.path.isdir(rt):
        probs.append("RUNNER_TEMP is missing or not a folder")
    else:
        probs += [f"RUNNER_TEMP: {p}" for p in lg.destination_problems(rt, probe=probe)]
        if _is_link(rt):
            probs.append("RUNNER_TEMP: is a junction, symlink or other redirect")
        if _inside(os.path.realpath(rt), os.path.realpath(repo)) or _inside(rt, repo):
            probs.append("RUNNER_TEMP is inside the repository")
    return list(dict.fromkeys(probs))


# ---------------------------------------------------------------- synthetic root
def root_problems(root, parent, lg, probe=None, repo=None):
    """Why `root` is not a safe synthetic root directly inside `parent`. Empty list = fine."""
    probs = []
    if not os.path.isabs(str(root)):
        return ["the synthetic root path is not absolute"]
    if _is_link(root):
        probs.append("the synthetic root is a junction, symlink or other redirect")
    if not os.path.isdir(root):
        probs.append("the synthetic root is not a folder")
    probs += lg.destination_problems(root, root=parent, probe=probe)
    if _norm(os.path.realpath(root)) != _norm(root):
        probs.append("the synthetic root resolves somewhere else")
    r = repo or REPO
    if _inside(os.path.realpath(root), os.path.realpath(r)):
        probs.append("the synthetic root is inside the repository")
    return list(dict.fromkeys(probs))


def bootstrap_record(path=None):
    p = os.path.abspath(path or BOOTSTRAP)
    if _is_link(p) or not os.path.isfile(p):
        raise GuardError("the bootstrap is missing or redirected")
    return {"path": os.path.realpath(p), "id": list(_fid(p)), "sha256": _sha256(p)}


def create_root(parent, lg, probe=None, repo=None, bootstrap=None):
    """Create and validate a fresh synthetic root inside `parent`. Returns (root, token). Exclusive creation; on a
    failed check the folder is left in place and reported, never force-deleted."""
    parent = os.path.abspath(parent)
    token = secrets.token_hex(16)
    root = os.path.join(parent, ROOT_PREFIX + secrets.token_hex(6))
    os.mkdir(root, 0o700)                                   # exclusive: fails if it exists
    probs = root_problems(root, parent, lg, probe, repo)
    if probs:
        raise GuardError(f"synthetic root refused ({'; '.join(probs)}); left in place: {root}")
    rec = {"token": token, "root_id": list(_fid(root)), "bootstrap": bootstrap_record(bootstrap)}
    fd = os.open(os.path.join(root, TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    for sub in ("proofs", "tmp", "home"):
        os.mkdir(os.path.join(root, sub), 0o700)
    return root, token


def read_root(root, token):
    """Check the root's token file and identity; return its record. Raises GuardError."""
    if not os.path.isabs(root):
        raise GuardError("the guard record's root is not absolute")
    if not os.path.isdir(root) or _is_link(root):
        raise GuardError("the synthetic root does not exist or is redirected")
    if _norm(os.path.realpath(root)) != _norm(root):
        raise GuardError("the synthetic root resolves somewhere else")
    tf = os.path.join(root, TOKEN_FILE)
    if _is_link(tf):
        raise GuardError("the token file is redirected")
    try:
        fd = os.open(tf, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise GuardError("the synthetic root has no readable token file") from None
    with os.fdopen(fd, "rb") as f:
        raw = f.read(4097)
    try:
        rec = json.loads(raw.decode("utf-8"))
        ok = isinstance(rec, dict) and isinstance(rec.get("token"), str) and isinstance(rec.get("bootstrap"), dict)
    except (ValueError, UnicodeDecodeError):
        ok = False
    if not ok or len(raw) > 4096:
        raise GuardError("the token file is malformed")
    if not hmac.compare_digest(rec["token"], token):
        raise GuardError("the guard token does not match the synthetic root")
    if list(_fid(root)) != list(rec.get("root_id") or []):
        raise GuardError("the synthetic root is not the folder the token was made for")
    return rec


def parse_guard(value):
    """'<root>|<token>' -> (root, token). Raises GuardError."""
    if not isinstance(value, str) or value.count("|") != 1:
        raise GuardError("the guard record is malformed")
    root, token = value.split("|")
    if not root or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise GuardError("the guard record is malformed")
    return root, token


def check_guard(value, lg, repo=None, identity=None):
    """Everything a child checks before installing its hook. Returns (root, token, record). Raises GuardError."""
    root, token = parse_guard(value)
    rec = read_root(root, token)
    ident = (identity or lg.identity)(repo or REPO)
    if ident.kind != lg.DEV:
        raise GuardError(f"this copy is {ident.kind}, not a DEV checkout")
    return root, token, rec


# ---------------------------------------------------------------- cleanup
def cleanup_root(root, token):
    """Remove the synthetic root. Re-checks the token and identity first; never follows a link (a symlink or junction
    is removed as a link, its target untouched); whatever can't be removed is left and reported. Returns the list of
    problems (empty = all removed)."""
    try:
        read_root(root, token)
    except GuardError as e:
        return [f"nothing deleted: {e}"]
    probs = []

    def _rm(path):
        try:
            entries = list(os.scandir(path))
        except OSError as e:
            probs.append(f"could not list {path} ({type(e).__name__})")
            return False
        for e in entries:
            full = e.path
            try:
                link = e.is_symlink() or bool(getattr(e, "is_junction", lambda: False)()) or \
                    bool(getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & _REPARSE)
                if link:
                    os.unlink(full)                       # removes the link itself, never what it points to
                elif e.is_dir(follow_symlinks=False):
                    if _rm(full):
                        os.rmdir(full)
                else:
                    try:
                        os.unlink(full)
                    except PermissionError:
                        os.chmod(full, stat.S_IWRITE | stat.S_IREAD)
                        os.unlink(full)
            except OSError as ex:
                probs.append(f"left in place: {full} ({type(ex).__name__})")
        return not probs

    if _rm(root):
        try:
            os.rmdir(root)
        except OSError as ex:
            probs.append(f"left in place: {root} ({type(ex).__name__})")
    return probs


# ---------------------------------------------------------------- Windows command lines
def _split_cmdline(s):
    """A Windows command line as the started program sees it (CommandLineToArgvW)."""
    import ctypes
    from ctypes import wintypes as w
    f = ctypes.windll.shell32.CommandLineToArgvW
    f.argtypes = (w.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    f.restype = ctypes.POINTER(w.LPWSTR)
    n = ctypes.c_int(0)
    p = f(s, ctypes.byref(n))
    if not p:
        raise GuardError("the command line could not be read")
    try:
        return [p[i] for i in range(n.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(p, ctypes.c_void_p))


# ---------------------------------------------------------------- the audit-hook policy
class Policy:
    """What a guarded process may do. role 'runner' (run_all) or 'child' (a test or a permitted Python child)."""

    def __init__(self, role, root, token, guard_value, record, repo=None):
        self.role, self.root, self.token, self.guard_value = role, os.path.abspath(root), token, guard_value
        self.repo = os.path.realpath(repo or REPO)
        self.tests = os.path.join(self.repo, "tests")
        self.root_id = _fid(self.root)
        self.boot = dict(record["bootstrap"])
        self.tmp, self.home = os.path.join(self.root, "tmp"), os.path.join(self.root, "home")
        self.exe = os.path.realpath(sys.executable)
        self.tl = threading.local()
        self.listeners = weakref.WeakSet()
        self.live_dirs = {}
        self.real_dirs = {}
        self.cmd = os.path.normcase(CMD_EXE)
        self.fsutil = os.path.normcase(FSUTIL_EXE)
        if WIN:
            _split_cmdline("x")                         # load shell32 now, not inside the hook
        self.handlers = {
            "open": self._open,
            "os.mkdir": lambda a: self._write(a[0], a[2] if len(a) > 2 else None),
            "os.rename": lambda a: (self._write(a[0], a[2], final_link_ok=True),
                                    self._write(a[1], a[3], final_link_ok=True)),
            "os.remove": lambda a: self._write(a[0], a[1], final_link_ok=True),
            "os.rmdir": lambda a: self._write(a[0], a[1], final_link_ok=True),
            "os.link": lambda a: (self._inside_root_real(a[0], "a hard link's source"), self._write(a[1], a[3])),
            "os.symlink": self._symlink,
            "os.truncate": lambda a: self._write(a[0]),
            "os.chmod": lambda a: self._write(a[0], a[2] if len(a) > 2 else None),
            "os.lchmod": lambda a: self._write(a[0], final_link_ok=True),
            "os.chown": lambda a: self._write(a[0], a[3] if len(a) > 3 else None),
            "os.lchown": lambda a: self._write(a[0], final_link_ok=True),
            "os.utime": lambda a: self._write(a[0], a[3] if len(a) > 3 else None),
            "os.chflags": lambda a: self._write(a[0]),
            "os.lchflags": lambda a: self._write(a[0], final_link_ok=True),
            "os.mkfifo": lambda a: self._write(a[0], a[2] if len(a) > 2 else None),
            "os.mknod": lambda a: self._write(a[0], a[3] if len(a) > 3 else None),
            "os.setxattr": lambda a: self._write(a[0]),
            "os.removexattr": lambda a: self._write(a[0]),
            "shutil.copyfile": lambda a: self._write(a[1]),
            "shutil.copymode": lambda a: self._write(a[1]),
            "shutil.copystat": lambda a: self._write(a[1]),
            "shutil.copytree": lambda a: self._write(a[1]),
            "shutil.move": lambda a: (self._write(a[0], final_link_ok=True), self._write(a[1])),
            "shutil.rmtree": lambda a: self._write(a[0], a[1] if len(a) > 1 else None),
            "shutil.chown": lambda a: self._write(a[0]),
            "socket.getaddrinfo": lambda a: self._name(a[0]),
            "socket.gethostbyname": lambda a: self._name(a[0]),
            "socket.gethostbyname_ex": lambda a: self._name(a[0]),
            "socket.gethostbyaddr": lambda a: self._name(a[0]),
            "socket.getnameinfo": lambda a: self._name(a[0][0] if isinstance(a[0], tuple) and a[0] else a[0]),
            "socket.sethostname": lambda a: self._deny("changing the host name"),
            "socket.bind": self._bind,
            "socket.connect": self._connect,
            "socket.sendto": self._connect,
            "socket.sendmsg": lambda a: None if len(a) < 2 or a[1] is None else self._connect(a),
            "subprocess.Popen": self._popen,
            "_winapi.CreateProcess": self._consume_launch,
            "os.posix_spawn": self._consume_launch,
            "os.system": lambda a: self._deny("os.system"),
            "os.exec": lambda a: self._deny("os.exec*"),
            "os.spawn": lambda a: self._deny("os.spawn*"),
            "os.startfile": lambda a: self._deny("os.startfile"),
            "os.startfile/2": lambda a: self._deny("os.startfile"),
            "os.fork": lambda a: self._deny("os.fork"),
            "os.forkpty": lambda a: self._deny("os.forkpty"),
        }

    # --- entry point for every audit event
    def hook(self, event, args):
        h = self.handlers.get(event)
        if h is None or getattr(self.tl, "busy", False):
            return
        self.tl.busy = True
        try:
            h(args)
        except PermissionError:
            self.tl.refused = getattr(self.tl, "refused", 0) + 1
            raise
        except Exception as e:                           # fail closed: a check that can't be made refuses
            self.tl.refused = getattr(self.tl, "refused", 0) + 1
            raise PermissionError(f"Refused by the test guard: {event} could not be checked "
                                  f"({type(e).__name__}: {e})") from None
        finally:
            self.tl.busy = False

    def _deny(self, what):
        raise PermissionError(f"Refused by the test guard: {what}")

    # --- self-test and verification
    def self_test(self):
        """THIS policy's hook must refuse a forbidden write and a forbidden program start (sys.audit only raises the
        event; nothing is written or started). A refusal by some other hook doesn't count."""
        outside = os.path.join(self.repo, "guard-self-test-must-be-refused")
        for ev, args in (("open", (outside, "w", os.O_WRONLY | os.O_CREAT)),
                         ("subprocess.Popen", (outside, [outside], None, None))):
            before = getattr(self.tl, "refused", 0)
            try:
                sys.audit(ev, *args)
            except PermissionError:
                if getattr(self.tl, "refused", 0) > before:
                    continue
            raise GuardError(f"the audit hook did not refuse a forbidden {ev}")

    def proof_path(self, name):
        return os.path.join(self.root, "proofs", name)

    def verify(self):
        self.self_test()
        read_root(self.root, self.token)
        if os.environ.get(ENV) != self.guard_value and self.role == "child":
            raise GuardError("the guard record in the environment changed")
        if not os.path.isfile(self.proof_path(_STATE["proof"])):
            raise GuardError("this process's proof file is missing")

    # --- filesystem
    def _resolve(self, path, dir_fd=None):
        if isinstance(path, int):
            return None
        p = os.fsdecode(os.fspath(path))
        if not os.path.isabs(p) and dir_fd not in (None, -1):
            if not sys.platform.startswith("linux"):
                raise PermissionError("Refused by the test guard: a folder handle that can't be resolved")
            p = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), p)
        return os.path.abspath(p)

    def _within_root(self, real):
        """`real` (a real path) is the root or below it, by text and by file identity."""
        if not _inside(real, self.root):
            return False
        q = real
        while True:
            try:
                if _fid(q) == self.root_id:
                    return True
            except FileNotFoundError:
                pass
            parent = os.path.dirname(q)
            if parent == q:
                return False
            q = parent

    def _write(self, path, dir_fd=None, final_link_ok=False):
        p = self._resolve(path, dir_fd)
        if p is None:
            return                                   # an already-open file handle: checked when it was opened
        if not _inside(p, self.root):
            self._deny(f"writing outside the synthetic test folder ({p})")
        rel = os.path.relpath(p, self.root)
        parts = [] if rel == "." else rel.split(os.sep)
        q, chain = self.root, [self.root]
        for part in parts:
            q = os.path.join(q, part)
            chain.append(q)
        check = chain if not final_link_ok else chain[:-1] if len(chain) > 1 else chain
        for c in check:
            if not os.path.lexists(c):
                break
            if _is_link(c):
                self._deny(f"writing through a link or junction inside the synthetic test folder ({p})")
        near = p
        while not os.path.lexists(near):
            near = os.path.dirname(near)
        if final_link_ok and near == p and _norm(p) != _norm(self.root):
            near = os.path.dirname(p)                # the entry itself may be a link: judge where it sits
        if not self._within_root(os.path.realpath(near)):
            self._deny(f"writing outside the synthetic test folder ({p})")

    def _inside_root_real(self, path, what):
        p = self._resolve(path)
        if p is None or not self._within_root(os.path.realpath(p)):
            self._deny(f"{what} outside the synthetic test folder")

    def _symlink(self, a):
        src, dst = a[0], a[1]
        d = self._resolve(dst, a[2] if len(a) > 2 else None)
        self._write(d)
        s = os.fsdecode(os.fspath(src))
        target = s if os.path.isabs(s) else os.path.join(os.path.dirname(d), s)
        if not self._within_root(os.path.realpath(target)):
            self._deny("a link pointing outside the synthetic test folder")

    def _open(self, a):
        path, mode, flags = (tuple(a) + (None, None, None))[:3]
        if isinstance(path, int):
            return
        write = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
            (isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
        if write:
            return self._write(path)
        self._read(os.path.abspath(os.fsdecode(os.fspath(path))))

    def _real_for_read(self, p):
        """realpath(p), with the real folder of p cached for folders outside the root (tests can't change those)."""
        d, name = os.path.split(p)
        if _inside(d, self.root):
            return os.path.realpath(p)
        rd = self.real_dirs.get(d)
        if rd is None:
            rd = self.real_dirs[d] = os.path.realpath(d)
        q = os.path.join(rd, name)
        return os.path.realpath(q) if (os.path.islink(q) or _is_link(q)) else q

    def _read(self, p):
        """Both the path as supplied and where it really leads are checked against the key-name and LIVE-folder
        rules. A path is exempt only if it is inside the synthetic root AND really stays there."""
        real = self._real_for_read(p)
        real_in = _inside(real, self.root) and self._within_root(real)
        for q in (p, real):
            if real_in and _inside(q, self.root):
                continue
            self._read_rules(q)

    def _read_rules(self, p):
        low = os.path.basename(p).lower()
        parts = [x.lower() for x in p.replace("\\", "/").split("/")]
        if low.endswith(KEY_SUFFIXES) or low.startswith(".env") or low in KEY_NAMES or ".openindex" in parts:
            self._deny("reading a key-like or live-marker file outside the synthetic test folder")
        d = os.path.dirname(p)
        while True:
            hit = self.live_dirs.get(d)
            if hit is None:
                hit = os.path.lexists(os.path.join(d, "LIVE_INSTANCE"))
                self.live_dirs[d] = hit
            if hit:
                self._deny("reading inside a folder that holds a LIVE_INSTANCE marker")
            up = os.path.dirname(d)
            if up == d:
                return
            d = up

    # --- network
    def _name(self, host):
        if host is None:
            return
        h = os.fsdecode(host) if isinstance(host, (bytes, bytearray)) else host
        if not isinstance(h, str) or h.lower() not in LOOPBACK:
            self._deny(f"looking up a non-loopback name ({h!r})")

    def _addr(self, sock, address, what):
        fam = getattr(sock, "family", None)
        if isinstance(address, (str, bytes, bytearray)):         # AF_UNIX path
            raw = address if isinstance(address, str) else os.fsdecode(bytes(address))
            if not raw or raw.startswith("\0"):
                self._deny(f"{what} an abstract local socket")
            return ("unix", raw)
        if not isinstance(address, tuple) or len(address) < 2:
            self._deny(f"{what} an address it can't check")
        host, port = address[0], address[1]
        host = os.fsdecode(host) if isinstance(host, (bytes, bytearray)) else host
        if not isinstance(host, str) or host.lower() not in LOOPBACK:
            self._deny(f"{what} a non-loopback address ({host!r}, family {fam})")
        if not isinstance(port, int) or port in LIVE_PORTS:
            self._deny(f"{what} the terminal's own port range 8765-8799 ({port})")
        return ("inet", (fam, host.lower(), port))

    def _bind(self, a):
        sock, address = a[0], a[1]
        kind, val = self._addr(sock, address, "binding to")
        if kind == "unix":
            self._write(val)
        self.listeners.add(sock)

    def _listening(self, s):
        import socket as _s
        if s.fileno() == -1:
            return False
        opt = getattr(_s, "SO_ACCEPTCONN", None)
        if opt is None:
            return False
        return bool(s.getsockopt(_s.SOL_SOCKET, opt))

    def _connect(self, a):
        sock, address = a[0], a[1]
        kind, val = self._addr(sock, address, "connecting to")
        if kind == "unix":
            self._inside_root_real(val, "a local socket")
            return
        import ipaddress
        import socket as _s
        fam, host, port = val
        if host == "localhost":
            want = {_s.AF_INET: "127.0.0.1", getattr(_s, "AF_INET6", -1): "::1"}.get(fam)
        else:
            want = host
        try:
            want_ip = ipaddress.ip_address(want) if want else None
        except ValueError:
            want_ip = None
        for s in list(self.listeners):
            try:
                if s.fileno() == -1 or s.family != fam or not self._listening(s):
                    continue
                name = s.getsockname()
                if name[1] == port and want_ip is not None and ipaddress.ip_address(name[0]) == want_ip:
                    return
            except (OSError, ValueError):
                continue
        self._deny(f"connecting to {host} port {port} (family {fam}): no listening socket of this process holds "
                   f"that address, family and port")

    # --- programs
    def _consume_launch(self, a):
        """_winapi.CreateProcess / os.posix_spawn: only as the second half of the subprocess.Popen just approved
        in this thread, with the same command line."""
        want, self.tl.pending = getattr(self.tl, "pending", None), None
        if want is None:
            self._deny("starting a program without an approved subprocess.Popen")
        got = a[1] if len(a) > 1 else None
        if not WIN and [os.fsdecode(os.fspath(x)) for x in (got or ())] != want:
            self._deny("os.posix_spawn with a command line other than the approved subprocess.Popen")

    def _popen(self, a):
        self.tl.pending = None
        executable, args, cwd, env = (tuple(a) + (None,) * 4)[:4]
        self.check_launch(executable, args, cwd, env)
        self.tl.pending = args if isinstance(args, str) else [os.fsdecode(os.fspath(x)) for x in args]

    def _env(self, env):
        e = os.environ if env is None else env
        out = {}
        for k, v in e.items():
            k, v = os.fsdecode(k), os.fsdecode(v)
            out[k.upper() if WIN else k] = v
        return out

    def _which(self, name, cwd, env):
        if os.path.isabs(name):
            return name if os.path.isfile(name) else None
        if os.sep in name or (os.altsep and os.altsep in name):
            # POSIX resolves a relative program path in the child's folder; Windows in the parent's
            base = os.getcwd() if WIN else (cwd or os.getcwd())
            p = os.path.abspath(os.path.join(base, name))
            return p if os.path.isfile(p) else None
        names = [name] if (not WIN or os.path.splitext(name)[1]) else [name + ".exe"]
        if WIN:
            sysroot = os.path.dirname(os.path.dirname(self.cmd))
            dirs = [os.path.dirname(sys.executable), os.getcwd(), os.path.join(sysroot, "System32"),
                    os.path.join(sysroot, "System"), sysroot]
        else:
            dirs = []
        dirs += [d for d in (env.get("PATH") or "").split(os.pathsep) if d]
        for d in dirs:
            for n in names:
                p = os.path.join(d, n)
                if os.path.isfile(p) and (WIN or os.access(p, os.X_OK)):
                    return os.path.abspath(p)
        return None

    def check_launch(self, executable, args, cwd, env):
        """Raise PermissionError unless (executable, args, cwd, env) is one of the allowed shapes."""
        if isinstance(args, (str, bytes)):
            argv = _split_cmdline(os.fsdecode(args)) if WIN else [os.fsdecode(args)]
        else:
            argv = [os.fsdecode(os.fspath(x)) for x in args]
        if not argv:
            self._deny("starting a program with no arguments")
        e = self._env(env)
        cwd = None if cwd is None else os.path.abspath(os.fsdecode(os.fspath(cwd)))
        exe = self._which(os.fsdecode(os.fspath(executable)) if executable else argv[0], cwd, e)
        if exe is None:
            self._deny(f"starting a program that doesn't resolve to exactly one file ({argv[0]!r})")
        real = os.path.normcase(os.path.realpath(exe))
        if real == os.path.normcase(self.exe):
            return self._python(argv, cwd, e)
        if self.role == "child":
            base = os.path.basename(real)
            if base in ("git", "git.exe"):
                return self._git(argv, cwd, e)
            given = os.fsdecode(os.fspath(executable)) if executable else argv[0]
            if WIN and real in (self.cmd, self.fsutil):
                if not os.path.isabs(given) or os.path.normcase(given) != real:
                    self._deny(f"{os.path.basename(real)} must be started by its exact absolute path "
                               f"({os.path.join(os.path.dirname(real), os.path.basename(real))})")
                return self._mklink(argv) if real == self.cmd else self._fsutil(argv)
        self._deny(f"starting this program ({os.path.basename(exe)})")

    def _guard_env_ok(self, e):
        if e.get(ENV) != self.guard_value:
            self._deny("starting a child with a different or missing guard record")
        if NOT_LIVE not in e:
            self._deny(f"starting a child without {NOT_LIVE}")
        for k in ("TMP", "TEMP", "TMPDIR"):
            if _norm(e.get(k, "")) != _norm(self.tmp):
                self._deny(f"starting a child whose {k} is not inside the synthetic test folder")
        for k in ("HOME",) + (("USERPROFILE",) if WIN else ()):
            if _norm(e.get(k, "")) != _norm(self.home):
                self._deny(f"starting a child whose {k} is not inside the synthetic test folder")
        bad = [k for k in e if k.upper().startswith("PYTHON") and k.upper() not in PYTHON_VARS_OK]
        if bad:
            self._deny(f"starting a child with interpreter variables ({', '.join(sorted(bad))})")
        if e.get("PYTHONDONTWRITEBYTECODE") != "1":
            self._deny("starting a child without PYTHONDONTWRITEBYTECODE=1")
        if any(k.upper().startswith("GIT_") for k in e):
            self._deny("starting a child with GIT_* variables")

    def check_bootstrap(self, path):
        p = os.path.abspath(path)
        if _is_link(p) or os.path.normcase(os.path.realpath(p)) != os.path.normcase(self.boot["path"]):
            self._deny("starting Python without the recorded bootstrap")
        if list(_fid(p)) != list(self.boot["id"]) or _sha256(p) != self.boot["sha256"]:
            self._deny("the bootstrap changed since the runner recorded it")

    def _python(self, argv, cwd, e):
        if len(argv) < 3:
            self._deny("starting Python without the bootstrap and a target")
        self.check_bootstrap(argv[1])
        self._guard_env_ok(e)
        target, rest = os.path.abspath(argv[2]), argv[3:]
        rt = os.path.realpath(target)
        if self.role == "runner":
            name = os.path.basename(rt)
            if rest or not (name.startswith("test_") and name.endswith(".py")) or not os.path.isfile(rt) \
                    or _is_link(target) or _fid(os.path.dirname(rt)) != _fid(self.tests):
                self._deny("the runner may only start tests/test_*.py")
            if cwd is None or _fid(cwd) != _fid(self.tests):
                self._deny("the runner starts tests only from the tests folder")
            return
        if cwd is not None and not (_fid(cwd) == _fid(self.tests) or self._within_root(os.path.realpath(cwd))):
            self._deny("starting a Python child from an unexpected folder")
        weekly = os.path.join(self.repo, "weekly_review.py")
        if os.path.isfile(weekly) and os.path.isfile(rt) and _fid(rt) == _fid(weekly):
            i, seen = 0, set()
            while i < len(rest):
                a = rest[i]
                if a not in WEEKLY_ARGS or a in seen:
                    self._deny(f"weekly_review.py with an unexpected argument ({a})")
                seen.add(a)
                if WEEKLY_ARGS[a]:
                    if i + 1 >= len(rest):
                        self._deny(f"weekly_review.py {a} without a value")
                    if a == "--root" and not self._within_root(os.path.realpath(rest[i + 1])):
                        self._deny("weekly_review.py --root outside the synthetic test folder")
                    i += 1
                i += 1
            if "--root" not in seen:
                self._deny("weekly_review.py without --root inside the synthetic test folder")
            return
        if not rt.lower().endswith(".py") or not os.path.isfile(rt) or not self._within_root(rt):
            self._deny("a Python child may only run weekly_review.py or a script inside the synthetic test folder")

    def _git(self, argv, cwd, e):
        if len(argv) < 2 or argv[1] not in GIT_READ_ONLY:
            self._deny(f"git {argv[1] if len(argv) > 1 else ''} (only diff, rev-parse, status, ls-files, log)")
        for x in argv[1:]:
            if x in GIT_FORBIDDEN or any(x.startswith(f + "=") or (f.startswith("--") and x.startswith(f))
                                         for f in GIT_FORBIDDEN):
                self._deny(f"git with {x}")
        if _fid(cwd or os.getcwd()) != _fid(self.repo):
            self._deny("git outside the repository folder")
        if any(k.upper().startswith("GIT_") for k in e):
            self._deny("git with GIT_* variables")

    def _plain(self, s):
        if not s or any(c in CMD_META for c in s):
            self._deny("a Windows command argument with special characters")

    def _exact_abs(self, s, what):
        """A path handed to cmd/fsutil must be judged exactly as the started program will read it: absolute with a
        drive letter, already normalised (no '.', '..', doubled or trailing separators), no device/UNC prefix.
        A relative path would be resolved against the child's working folder, which may differ from ours."""
        self._plain(s)
        drive = os.path.splitdrive(s)[0]
        if not (len(drive) == 2 and drive[1] == ":") or not os.path.isabs(s) or os.path.normpath(s) != s \
                or s.startswith(("\\\\", "//")):
            self._deny(f"{what} must be an exact absolute path ({s!r})")
        return s

    def _mklink(self, argv):
        if len(argv) != 6 or [x.lower() for x in argv[1:4]] != ["/c", "mklink", "/j"]:
            self._deny("cmd.exe other than 'cmd /c mklink /J <link> <target>'")
        link = self._exact_abs(argv[4], "the mklink link")
        target = self._exact_abs(argv[5], "the mklink target")
        if os.path.lexists(link):
            self._deny("mklink over an existing path")
        self._write(link)
        if not os.path.isdir(target) or not self._within_root(os.path.realpath(target)):
            self._deny("mklink /J to a target outside the synthetic test folder")

    def _fsutil(self, argv):
        if len(argv) != 5 or [x.lower() for x in argv[1:3]] != ["file", "setcasesensitiveinfo"] \
                or argv[4].lower() != "enable":
            self._deny("fsutil other than 'file setCaseSensitiveInfo <folder> enable'")
        d = self._exact_abs(argv[3], "the fsutil folder")
        if not os.path.isdir(d) or _is_link(d):
            self._deny("fsutil on something that is not a plain folder")
        self._write(d)


# ---------------------------------------------------------------- activation
def _install(policy, install):
    install(policy.hook)
    policy.self_test()


def child_env(root, token, base=None):
    """The environment every guarded Python process gets."""
    e = dict(os.environ if base is None else base)
    for k in list(e):
        if (k.upper().startswith("PYTHON") and k.upper() not in PYTHON_VARS_OK) or k.upper().startswith("GIT_") \
                or k.upper() in ("TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE"):
            del e[k]
    e.update({ENV: f"{root}|{token}", NOT_LIVE: "1", "PYTHONDONTWRITEBYTECODE": "1",
              "TMP": os.path.join(root, "tmp"), "TEMP": os.path.join(root, "tmp"),
              "TMPDIR": os.path.join(root, "tmp"), "HOME": os.path.join(root, "home")})
    if WIN:
        e["USERPROFILE"] = os.path.join(root, "home")
    return e


def _write_proof(policy, name, content):
    fd = os.open(policy.proof_path(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(content, f)
    _STATE["proof"] = name


def activate_child(target, args=(), install=None, identity=None):
    """Called by tests/_guard/bootstrap.py before the target is read. Raises on any failure (the bootstrap then
    exits 97)."""
    if _STATE.get("role"):
        raise GuardError("the guard is already active in this process")
    value = os.environ.get(ENV)
    if not value:
        raise GuardError("no guard record (tests start only through tests/run_all.py)")
    lg = live_guard()
    root, token, rec = check_guard(value, lg, identity=identity)
    policy = Policy("child", root, token, value, rec)
    for k in ("TMP", "TEMP", "TMPDIR"):
        if _norm(os.environ.get(k, "")) != _norm(policy.tmp):
            raise GuardError(f"{k} is not the synthetic temp folder")
    import tempfile
    tempfile.tempdir = policy.tmp
    sys.dont_write_bytecode = True
    _install(policy, install or sys.addaudithook)
    _STATE.update(role="child", policy=policy, root=root, token=token)
    _write_proof(policy, proof_key(target, args), {"pid": os.getpid(), "target": os.path.abspath(target)})
    return policy


class Runner:
    """The runner's side: verified launches of tests/test_*.py through the recorded bootstrap."""

    def __init__(self, policy, bootstrap=None, spawn=None):
        self.policy = policy
        self.root, self.token = policy.root, policy.token
        self.bootstrap = os.path.abspath(bootstrap or BOOTSTRAP)
        self.record = bootstrap_record(self.bootstrap)       # realpath, identity and SHA-256, recorded now
        self.spawn = spawn or _spawn

    def verify(self):
        self.policy.self_test()
        read_root(self.root, self.token)
        if not os.path.isfile(self.policy.proof_path("runner.ok")):
            raise GuardError("the runner's proof file is missing")

    def check_bootstrap(self):
        p = self.bootstrap
        if _is_link(p) or not os.path.isfile(p):
            raise GuardError("the bootstrap is missing or redirected")
        if os.path.normcase(os.path.realpath(p)) != os.path.normcase(self.record["path"]) \
                or list(_fid(p)) != list(self.record["id"]) or _sha256(p) != self.record["sha256"]:
            raise GuardError("the bootstrap changed after the runner recorded it")

    def env(self):
        return child_env(self.root, self.token)

    def launch(self, target, args=(), cwd=None, timeout=1800):
        """Start one target through the bootstrap. Returns (returncode, stdout, stderr, proof_ok). Raises GuardError
        (nothing started) if the runner or the bootstrap no longer checks out."""
        self.verify()
        self.check_bootstrap()
        argv = [sys.executable, self.bootstrap, os.path.abspath(str(target)), *[str(a) for a in args]]
        rc, out, err, pid = self.spawn(argv, cwd or self.policy.tests, self.env(), timeout)
        return rc, out, err, self.proof_ok(target, args, pid)

    def proof_ok(self, target, args, pid):
        p = self.policy.proof_path(proof_key(target, args))
        try:
            if _is_link(p) or not os.path.isfile(p):
                return False
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
            return isinstance(rec, dict) and rec.get("pid") == pid
        except (OSError, ValueError):
            return False

    def cleanup(self):
        return cleanup_root(self.root, self.token)


def _spawn(argv, cwd, env, timeout):
    import subprocess
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         errors="replace")
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return None, out, err + "\n(timed out)", p.pid
    return p.returncode, out, err, p.pid


def activate_runner(install=None, env=None, repo=None):
    """tests/run_all.py: gate, synthetic root, bootstrap record, hook with the launch policy, self-test, proof.
    Raises GuardError (run_all exits 2, nothing launched). `install` exists only as a Python argument for the
    in-process unit test of the self-test; there is no command-line or environment switch."""
    if _STATE.get("role"):
        raise GuardError("the guard is already active in this process")
    if ENV in os.environ:
        raise GuardError("run_all.py was started from inside a guarded test")
    env = os.environ if env is None else env
    lg = live_guard(repo)
    probs = gate_problems(env, repo or REPO, lg)
    if probs:
        raise GuardError("; ".join(probs))
    root, token = create_root(env["RUNNER_TEMP"], lg, repo=repo)
    try:
        rec = read_root(root, token)
        policy = Policy("runner", root, token, f"{root}|{token}", rec, repo)
        runner = Runner(policy)
        sys.dont_write_bytecode = True
        _install(policy, install or sys.addaudithook)
        _STATE.update(role="runner", policy=policy, root=root, token=token)
        _write_proof(policy, "runner.ok", {"pid": os.getpid()})
        runner.verify()
    except (GuardError, OSError) as e:
        raise GuardError(f"{e}; the synthetic root is left in place: {root}") from None
    return runner


if __name__ == "__main__":
    refuse("tests/_isolation.py is not an entry point (run the tests through tests/run_all.py in GitHub Actions).")
