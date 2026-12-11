"""The test guard itself (Phase 7, PR B1; tests/_isolation.py and tests/_guard/bootstrap.py). Runs only under
tests/run_all.py, inside the synthetic root. Every refusal below is a real attempt made by this process or by a
real child process; nothing is mocked except where a line says "in-process unit test". Windows-only cases print
SKIP on Linux and count nothing; on Windows a failed mklink /J is a FAIL."""
import _isolation; _isolation.ensure_active()  # noqa: E702,I001  (test guard: must stay the first statement)
import ast, importlib.util, json, os, shutil, socket, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ISO = _isolation
POL = ISO._STATE["policy"]
ROOT = Path(POL.root)
REPO = Path(ISO.REPO)
TESTS = REPO / "tests"
WIN = sys.platform == "win32"
LG = ISO.live_guard()
R, COUNT = [], {"skipped": 0, "junction": 0}


def check(n, c, i=""):
    R.append(bool(c))
    print(("PASS " if c else "FAIL ") + n, i)


def skip(n, why):
    COUNT["skipped"] += 1
    print(f"SKIP {n} ({why})")


def refused(fn):
    """True only if fn() was refused by the guard (PermissionError, possibly wrapped by urllib)."""
    try:
        fn()
    except PermissionError:
        return True
    except urllib.error.URLError as e:
        return isinstance(e.reason, PermissionError)
    return False


WORK = Path(tempfile.mkdtemp(prefix="isolation_"))
check("tempfile is redirected into the synthetic root", ISO._inside(str(WORK), str(ROOT)), WORK)
check("HOME is inside the synthetic root", ISO._inside(str(Path.home()), str(ROOT)), Path.home())

N = [0]


def sentinel_script(extra=""):
    """A child script whose FIRST statement writes the sentinel file named in argv[1]."""
    N[0] += 1
    p = WORK / f"sentinel_{N[0]}.py"
    p.write_text("import sys\nopen(sys.argv[1], 'w').write('ran')\n" + extra, encoding="utf-8")
    return p, WORK / f"sentinel_{N[0]}.txt"


def popen_child(argv, **kw):
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kw)
    out, err = p.communicate(timeout=180)
    return p.returncode, out, err, p.pid


def proof_for(target, args, pid):
    f = ROOT / "proofs" / ISO.proof_key(target, args)
    try:
        return f.is_file() and json.loads(f.read_text(encoding="utf-8")).get("pid") == pid
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- 1. static: entry points and inventory
probs = ISO.inventory_problems()
check("inventory: every Python file under tests/ and dev/test_* is classified, nothing stale, classes match the code",
      not probs, probs[:5])
inv = ISO.load_inventory()
check("inventory: 64 entries (40 test files, run_all, 16 UI files, 5 support files, 2 deferred to PR C)",
      len(inv) == 64 and sum(1 for k in inv if k.startswith("tests/test_")) == 40, len(inv))
check("every test file run_all discovers is class G or I", all(inv.get(os.path.relpath(f, REPO).replace(os.sep, "/"))
                                                               in ("G", "I") for f in ISO.discover_tests()))
check("every tests/ui/*.py (except the block itself) starts with the UI block",
      all(not ISO.entry_class_problems(str(p), "U") for p in (TESTS / "ui").glob("*.py") if p.name != "_ui_blocked.py"))
for n, src in {"a project import before _setup": "import sys\nimport terminal\nimport _setup\n",
               "a call before _setup": "import os\nos.getcwd()\nimport _setup\n",
               "a non-allow-listed module before _setup": "import socket\nimport _setup\n"}.items():
    f = WORK / "classify_probe.py"
    f.write_text(src, encoding="utf-8")
    check(f"classifier: {n} is caught", bool(ISO.entry_class_problems(str(f), "G")))
f.write_text('"""doc"""\nimport sys, json\nfrom pathlib import Path\nimport _setup\nimport terminal\n', encoding="utf-8")
check("classifier control: stdlib imports then _setup is class G", not ISO.entry_class_problems(str(f), "G"))
extra = [str(p.relative_to(REPO)) for p in REPO.rglob("*") if p.name in ("sitecustomize.py", "usercustomize.py")
         and ".git" not in p.parts]
check("no sitecustomize.py or usercustomize.py anywhere in the repository", not extra, extra)
run_all = ast.parse((TESTS / "run_all.py").read_text(encoding="utf-8"))
launches = [ast.unparse(n.func) for n in ast.walk(run_all) if isinstance(n, ast.Call)
            and ast.unparse(n.func).endswith(("launch", "run", "Popen", "system", "call", "check_output"))]
check("run_all.py starts tests only through runner.launch() (no other program start)", launches == ["runner.launch"],
      launches)
check("run_all.py: the guard is loaded before anything else", not ISO.entry_class_problems(str(TESTS / "run_all.py"), "R"))

# ---------------------------------------------------------------- 2. the CI checker refuses a disallowed invocation
ce = TESTS / "check_entrypoints.py"
spec = importlib.util.spec_from_file_location("check_entrypoints_refusal_probe", ce)
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
    ce_refused = False
except ImportError as e:
    ce_refused = "workflow step" in str(e)
check("check_entrypoints.py refuses being imported (in-process; it never starts a copy of itself)", ce_refused)
src = ce.read_text(encoding="utf-8")
tree = ast.parse(src)
run_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run"), None)
calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)
         and ast.unparse(n.func).startswith(("subprocess.", "os.system", "os.spawn", "os.exec"))]
check("check_entrypoints.py starts programs only through _run(), which refuses to name itself",
      run_fn is not None and "check_entrypoints" in ast.unparse(run_fn)
      and all(ast.unparse(n).startswith("subprocess.run") for n in ast.walk(run_fn) if isinstance(n, ast.Call)
              and ast.unparse(n.func).startswith("subprocess.")) and len(calls) == 1, calls)

# ---------------------------------------------------------------- 3. activation inside a real child (correction 1)
s_ok, sent_ok = sentinel_script()
rc, out, err, pid = popen_child(ISO.python_child_argv(s_ok, sent_ok))
check("control: a valid P2 child (correct token, real bootstrap) runs and writes its sentinel",
      rc == 0 and sent_ok.is_file() and sent_ok.read_text() == "ran", (rc, err[-300:]))
check("control: ...and left its proof file", proof_for(s_ok, [str(sent_ok)], pid))
s_bad, sent_bad = sentinel_script()
(ROOT / "proofs" / ISO.proof_key(s_bad, [str(sent_bad)])).mkdir()      # the child's own proof slot is now a folder
rc, out, err, pid = popen_child(ISO.python_child_argv(s_bad, sent_bad))
check("valid launch, activation fails INSIDE the child (its proof slot is a folder) -> exit 97",
      rc == 97, (rc, err[-300:]))
check("...stderr has the guard line and stdout is empty", "test guard failed to activate" in err and not out.strip(),
      err[-200:])
check("...the target's first statement never ran (sentinel absent)", not sent_bad.exists())

s_tok, sent_tok = sentinel_script()
env = dict(os.environ)
env[ISO.ENV] = f"{POL.root}|{'0' * 32}"
check("a different token is refused by the parent at launch (PermissionError, no process)",
      refused(lambda: subprocess.run(ISO.python_child_argv(s_tok, sent_tok), env=env, capture_output=True)))
check("...the sentinel is absent", not sent_tok.exists())


def env_with(**kw):
    e = dict(os.environ)
    for k, v in kw.items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    return e


s_v, sent_v = sentinel_script()
argv_ok = ISO.python_child_argv(s_v, sent_v)
violations = {
    "no guard record": (argv_ok, env_with(**{ISO.ENV: None})),
    f"{ISO.NOT_LIVE} removed": (argv_ok, env_with(**{ISO.NOT_LIVE: None})),
    "PYTHONPATH set": (argv_ok, env_with(PYTHONPATH=str(WORK))),
    "PYTHONHOME set": (argv_ok, env_with(PYTHONHOME=str(WORK))),
    "PYTHONSTARTUP set": (argv_ok, env_with(PYTHONSTARTUP=str(s_v))),
    "TMP outside the root": (argv_ok, env_with(TMP=str(REPO))),
    "HOME outside the root": (argv_ok, env_with(HOME=str(REPO))),
    "a GIT_* variable": (argv_ok, env_with(GIT_DIR=str(REPO))),
    "-S": ([sys.executable, "-S", ISO.BOOTSTRAP, str(s_v), str(sent_v)], None),
    "-I": ([sys.executable, "-I", ISO.BOOTSTRAP, str(s_v), str(sent_v)], None),
    "-E": ([sys.executable, "-E", ISO.BOOTSTRAP, str(s_v), str(sent_v)], None),
    "-c": ([sys.executable, "-c", "open(r'%s','w')" % sent_v], None),
    "-m": ([sys.executable, "-m", "json.tool", str(s_v)], None),
    "without the bootstrap": ([sys.executable, str(s_v), str(sent_v)], None),
    "a bootstrap copy": ([sys.executable, str(WORK / "bootstrap.py"), str(s_v), str(sent_v)], None),
    "a test file (only the runner starts tests)": (ISO.python_child_argv(TESTS / "test_flip.py"), None),
    "a script outside the root and repository": (ISO.python_child_argv(Path(ISO.REPO).parent / "x.py"), None),
    "a repository script other than weekly_review.py": (ISO.python_child_argv(REPO / "backup_data.py"), None),
    "weekly_review.py --root outside the root": (ISO.python_child_argv(REPO / "weekly_review.py", "--root", str(REPO)),
                                                 None),
    "weekly_review.py with an unexpected argument": (
        ISO.python_child_argv(REPO / "weekly_review.py", "--root", str(WORK), "--upload"), None),
}
shutil.copy(ISO.BOOTSTRAP, WORK / "bootstrap.py")
for n, (argv, e) in violations.items():
    check(f"launch refused at Popen: {n}", refused(lambda: subprocess.run(argv, env=e, capture_output=True, timeout=60)))
check("...none of them ran the sentinel", not sent_v.exists())
exe_copy = WORK / ("python_copy" + (".exe" if WIN else ""))
shutil.copy2(sys.executable, exe_copy)
check("launch refused: another interpreter (a copy of python)",
      refused(lambda: subprocess.run([str(exe_copy), ISO.BOOTSTRAP, str(s_v), str(sent_v)], capture_output=True)))

# ---------------------------------------------------------------- 4. bootstrap changed after recording (correction 2)
spawned = []


def spawn_real_bootstrap(argv, cwd, env, timeout):
    """In-process unit test: this process's own launch policy only accepts the real bootstrap, so the launch that
    Runner.launch() allows is made with the real bootstrap in place of the (byte-identical) copy."""
    spawned.append(list(argv))
    p = subprocess.Popen([argv[0], ISO.BOOTSTRAP] + argv[2:], cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    out, err = p.communicate(timeout=timeout)
    return p.returncode, out, err, p.pid


def boot_copy(name):
    d = WORK / name
    d.mkdir()
    shutil.copy2(ISO.BOOTSTRAP, d / "bootstrap.py")
    return d / "bootstrap.py"


c1 = boot_copy("boot_control")
r1 = ISO.Runner(POL, bootstrap=c1, spawn=spawn_real_bootstrap)
s4, sent4 = sentinel_script()
rc, out, err, proof = r1.launch(s4, [str(sent4)])
check("control: runner over an unchanged bootstrap copy launches and the sentinel is written",
      rc == 0 and proof and sent4.is_file() and len(spawned) == 1, (rc, err[-300:]))
c2 = boot_copy("boot_changed")
r2 = ISO.Runner(POL, bootstrap=c2, spawn=spawn_real_bootstrap)        # records realpath, identity, SHA-256 now
data = bytearray(c2.read_bytes())
data[len(data) // 2] ^= 0x01                                           # one byte changed AFTER recording
with open(c2, "r+b") as fh:                                            # in place: same file, same identity
    fh.write(data)
s5, sent5 = sentinel_script()
try:
    r2.launch(s5, [str(sent5)])
    ok = False
except ISO.GuardError as e:
    ok = "changed" in str(e)
check("bootstrap changed by one byte after the runner recorded it -> launch refused", ok)
check("...no child was started and the sentinel is absent", len(spawned) == 1 and not sent5.exists())
c3 = boot_copy("boot_deleted")
r3 = ISO.Runner(POL, bootstrap=c3, spawn=spawn_real_bootstrap)
c3.unlink()                                                            # deleted AFTER recording
s6, sent6 = sentinel_script()
try:
    r3.launch(s6, [str(sent6)])
    ok = False
except ISO.GuardError:
    ok = True
check("bootstrap deleted after the runner recorded it -> launch refused, nothing started",
      ok and len(spawned) == 1 and not sent6.exists())
check("the real bootstrap was never modified", ISO._sha256(ISO.BOOTSTRAP) == POL.boot["sha256"])

# ---------------------------------------------------------------- 5. activation unit tests (in-process)
roots = WORK / "roots"
roots.mkdir()
sub_root, sub_token = ISO.create_root(str(roots), LG)
check("create_root: a fresh, validated root with a token file", (Path(sub_root) / ISO.TOKEN_FILE).is_file())
good = f"{sub_root}|{sub_token}"
try:
    ISO.check_guard(good, LG)
    ok = True
except ISO.GuardError as e:
    ok = str(e)
check("check_guard control: the valid record passes", ok is True, ok)


def reason(value, **kw):
    try:
        ISO.check_guard(value, LG, **kw)
        return None
    except ISO.GuardError as e:
        return str(e)


cases = {
    "no separator": sub_root,
    "token not hex": f"{sub_root}|{'z' * 32}",
    "token too short": f"{sub_root}|abc",
    "a relative root": f"relative/root|{sub_token}",
    "a root that doesn't exist": f"{sub_root}-missing|{sub_token}",
    "the wrong token": f"{sub_root}|{'1' * 32}",
}
for n, v in cases.items():
    check(f"check_guard refuses {n}", reason(v) is not None, reason(v))


class Ident:
    def __init__(self, kind): self.kind = kind


check("check_guard refuses when live_guard does not say DEV", reason(good, identity=lambda r: Ident(LG.UNKNOWN)))
tf = Path(sub_root) / ISO.TOKEN_FILE
saved = tf.read_bytes()
tf.write_text("not json", encoding="utf-8")
check("check_guard refuses a malformed token file", reason(good) is not None)
tf.write_bytes(saved)
if WIN:
    link_root = roots / "junction_root"
    r_ = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(link_root), sub_root], capture_output=True)
    check("[real junction] mklink /J creates a junction to a valid root", r_.returncode == 0, r_.stderr)
    COUNT["junction"] += r_.returncode == 0
else:
    link_root = roots / "symlink_root"
    os.symlink(sub_root, link_root, target_is_directory=True)
check("check_guard refuses a root reached through a symlink/junction",
      reason(f"{link_root}|{sub_token}") is not None, reason(f"{link_root}|{sub_token}"))

iso2 = importlib.util.module_from_spec(importlib.util.spec_from_file_location("_isolation_unit", ISO.__file__))
iso2.__spec__.loader.exec_module(iso2)
saved_env = os.environ.pop(ISO.ENV)
try:
    try:
        iso2.activate_child(str(s_ok), [], install=lambda h: None)
        msg = None
    except iso2.GuardError as e:
        msg = str(e)
finally:
    os.environ[ISO.ENV] = saved_env
check("activate_child refuses without a guard record", msg and "no guard record" in msg, msg)
try:
    iso2.activate_child(str(s_ok), ["unit"], install=lambda h: None)       # installs nothing
    msg = None
except iso2.GuardError as e:
    msg = str(e)
check("activate_child refuses when the audit hook didn't really install (self-test)", msg and "did not refuse" in msg,
      msg)
rt = WORK / "runner_temp"
rt.mkdir()
fake_env = {"GITHUB_ACTIONS": "true", "CI": "true", "GITHUB_WORKSPACE": str(REPO), "RUNNER_TEMP": str(rt)}
iso3 = importlib.util.module_from_spec(importlib.util.spec_from_file_location("_isolation_unit3", ISO.__file__))
iso3.__spec__.loader.exec_module(iso3)
discovered = []
iso3.discover_tests = lambda repo=None: discovered.append(1) or []
saved_env = os.environ.pop(ISO.ENV)
try:
    try:
        iso3.activate_runner(install=lambda h: None, env=fake_env)
        msg = None
    except iso3.GuardError as e:
        msg = str(e)
finally:
    os.environ[ISO.ENV] = saved_env
check("activate_runner: the hook self-test fails when nothing is installed -> refused (in-process unit test)",
      msg and "did not refuse" in msg, msg)
check("...before any test was discovered, and the root it made is left in place and reported",
      not discovered and "left in place" in (msg or ""))
for n, e in {"GITHUB_ACTIONS missing": {**fake_env, "GITHUB_ACTIONS": ""},
             "GITHUB_WORKSPACE elsewhere": {**fake_env, "GITHUB_WORKSPACE": str(WORK)},
             "RUNNER_TEMP missing": {k: v for k, v in fake_env.items() if k != "RUNNER_TEMP"},
             "RUNNER_TEMP inside the repository": {**fake_env, "RUNNER_TEMP": str(TESTS)}}.items():
    check(f"gate refuses: {n}", bool(ISO.gate_problems(e, str(REPO), LG)), ISO.gate_problems(e, str(REPO), LG))
check("gate control: a consistent environment passes", not ISO.gate_problems(fake_env, str(REPO), LG),
      ISO.gate_problems(fake_env, str(REPO), LG))

# ---------------------------------------------------------------- 6. network
check("external connect (192.0.2.1) refused", refused(lambda: socket.socket().connect(("192.0.2.1", 80))))
check("external connect_ex refused", refused(lambda: socket.socket().connect_ex(("192.0.2.1", 80))))
check("external create_connection refused", refused(lambda: socket.create_connection(("192.0.2.1", 80), timeout=2)))
check("urllib to example.org refused at name resolution",
      refused(lambda: urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://example.org", timeout=5)))
check("name lookup of a public host refused", refused(lambda: socket.getaddrinfo("example.org", 443)))
check("UDP sendto refused", refused(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", 9))))
check("UDP sendto an external address refused",
      refused(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 53))))
try:
    s6_ = socket.socket(socket.AF_INET6)
    check("IPv6 non-loopback connect refused", refused(lambda: s6_.connect(("2001:db8::1", 80, 0, 0))))
except OSError as e:
    skip("IPv6 non-loopback connect", f"no IPv6 sockets here ({e})")
check("bind 0.0.0.0 refused", refused(lambda: socket.socket().bind(("0.0.0.0", 0))))
check("bind to all interfaces ('') refused", refused(lambda: socket.socket().bind(("", 0))))
for port in (8765, 8766, 8799):
    check(f"bind 127.0.0.1:{port} (the terminal's range) refused", refused(lambda: socket.socket().bind(("127.0.0.1", port))))
    check(f"connect 127.0.0.1:{port} refused with nothing listening",
          refused(lambda: socket.socket().connect(("127.0.0.1", port))))


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        b = b"hello"
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}/", timeout=10) as r:
    check("in-process server on an OS-assigned port: allowed", r.status == 200 and r.read() == b"hello")
for lp in (8765, 8766, 8799):
    check(f"connect 127.0.0.1:{lp} refused while an in-process listener holds another port",
          refused(lambda: socket.socket().connect(("127.0.0.1", lp))))
srv.shutdown()
srv.server_close()
check("a closed in-process server: connect refused", refused(lambda: socket.socket().connect(("127.0.0.1", port))))
ls, port_file, done = sentinel_script(
    "import socket, time, pathlib\n"
    "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()\n"
    "pathlib.Path(sys.argv[2]).write_text(str(s.getsockname()[1]))\n"
    "t = time.time()\n"
    "while not pathlib.Path(sys.argv[3]).exists() and time.time() - t < 60: time.sleep(0.1)\n"), \
    WORK / "child_port.txt", WORK / "child_done.txt"
ls_script, ls_sent = ls
child = subprocess.Popen(ISO.python_child_argv(ls_script, ls_sent, port_file, done), stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
t0 = time.time()
while not port_file.exists() and time.time() - t0 < 60 and child.poll() is None:
    time.sleep(0.1)
cport = int(port_file.read_text()) if port_file.exists() else None
check("a server owned by a child process: the child could listen", cport is not None, child.poll())
check("...connecting to it from this process is refused",
      cport is not None and refused(lambda: socket.socket().connect(("127.0.0.1", cport))))
done.write_text("done")
child.communicate(timeout=60)

# ---------------------------------------------------------------- 7. programs
check("shell=True refused", refused(lambda: subprocess.run("echo hi", shell=True, capture_output=True)))
check("os.system refused", refused(lambda: os.system("echo hi")))
check("an unknown program refused", refused(lambda: subprocess.run(["definitely-not-a-program-b1"], capture_output=True)))
check("a folder as the program refused", refused(lambda: subprocess.run([str(WORK)], capture_output=True)))
if hasattr(os, "posix_spawn"):
    check("os.posix_spawn without an approved Popen refused",
          refused(lambda: os.posix_spawn(sys.executable, [sys.executable, "-c", "pass"], dict(os.environ))))
if hasattr(os, "spawnv"):
    check("os.spawnv refused", refused(lambda: os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", "pass"])))
git = shutil.which("git")
if git:
    r_ = subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True)
    check("P3 control: read-only git in the repository works", r_.returncode == 0, r_.stderr[-200:])
    for n, args, cwd in [("git -c (config override)", ["git", "-c", "core.pager=cat", "status"], REPO),
                         ("git -C (other folder)", ["git", "-C", str(WORK), "status"], REPO),
                         ("git --git-dir", ["git", "--git-dir=.git", "status"], REPO),
                         ("git status --git-dir", ["git", "status", "--git-dir=.git"], REPO),
                         ("git push", ["git", "push"], REPO), ("git config", ["git", "config", "user.name", "x"], REPO),
                         ("git commit", ["git", "commit", "-m", "x"], REPO),
                         ("git diff --output (writes a file)", ["git", "diff", f"--output={WORK / 'd.txt'}"], REPO),
                         ("git outside the repository", ["git", "status"], WORK)]:
        check(f"refused: {n}", refused(lambda: subprocess.run(args, cwd=cwd, capture_output=True)))
    check("refused: git with GIT_* variables",
          refused(lambda: subprocess.run(["git", "status"], cwd=REPO, env=env_with(GIT_DIR=str(REPO / ".git")),
                                         capture_output=True)))
else:
    skip("git checks", "git not found")
if WIN:
    tgt = WORK / "mk_target"
    tgt.mkdir()
    lnk = WORK / "mk_link"
    r_ = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(lnk), str(tgt)], capture_output=True)
    check("[real junction] P4 control: mklink /J inside the root works", r_.returncode == 0 and lnk.exists(), r_.stderr)
    COUNT["junction"] += r_.returncode == 0
    check("mklink over an existing link refused",
          refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(lnk), str(tgt)], capture_output=True)))
    check("mklink /J to a target outside the root refused",
          refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(WORK / "mk2"), str(REPO)], capture_output=True)))
    check("mklink with the link outside the root refused",
          refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(REPO / "mk3"), str(tgt)], capture_output=True)))
    cmd_copy = WORK / "cmd.exe"
    shutil.copy2(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"), cmd_copy)
    check("another cmd.exe refused",
          refused(lambda: subprocess.run([str(cmd_copy), "/c", "mklink", "/J", str(WORK / "mk4"), str(tgt)],
                                         capture_output=True)))
    check("cmd /c with anything but mklink refused", refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "echo", "hi"], capture_output=True)))
else:
    skip("mklink /J launch checks", "not Windows")

# ---------------------------------------------------------------- 8. a permitted child inherits the guard
probe, probe_sent = sentinel_script(
    "import json, os, socket\n"
    "res = {}\n"
    "def t(name, fn):\n"
    "    try:\n        fn(); res[name] = 'allowed'\n"
    "    except PermissionError: res[name] = 'refused'\n"
    "    except Exception as e: res[name] = type(e).__name__\n"
    f"t('connect', lambda: socket.socket().connect(('192.0.2.1', 80)))\n"
    f"t('write', lambda: open({str(REPO / 'child-must-not-write.txt')!r}, 'w'))\n"
    "t('system', lambda: os.system('echo hi'))\n"
    "open(sys.argv[2], 'w').write(json.dumps(res))\n")
res_file = WORK / "child_results.json"
rc, out, err, pid = popen_child(ISO.python_child_argv(probe, probe_sent, res_file))
res = json.loads(res_file.read_text()) if res_file.exists() else {}
check("child: an external connect, a write outside the root and os.system are all refused inside the child",
      rc == 0 and res == {"connect": "refused", "write": "refused", "system": "refused"}, (rc, res, err[-200:]))
check("child: ...and its proof file exists", proof_for(probe, [str(probe_sent), str(res_file)], pid))
check("child: the repository file was not created", not (REPO / "child-must-not-write.txt").exists())

# ---------------------------------------------------------------- 9. file system
outside = Path(POL.root).parent / "b1-guard-outside.txt"
check("write outside the root (RUNNER_TEMP) refused", refused(lambda: open(outside, "w")))
check("write into the repository refused", refused(lambda: (REPO / "b1-guard-repo.txt").write_text("x")))
check("os.mkdir outside the root refused", refused(lambda: os.mkdir(REPO / "b1-guard-dir")))
check("rename into the repository refused", refused(lambda: os.rename(s_ok, REPO / "b1-moved.py")))
check("rmtree outside the root refused", refused(lambda: shutil.rmtree(str(REPO / "no-such-folder-b1"))))
check("os.remove outside the root refused", refused(lambda: os.remove(str(REPO / "no-such-file-b1"))))
real_dir = WORK / "real_dir"
real_dir.mkdir()
if WIN:
    in_link = WORK / "in_link"
    r_ = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(in_link), str(real_dir)], capture_output=True)
    check("[real junction] mklink /J inside the root", r_.returncode == 0, r_.stderr)
    COUNT["junction"] += r_.returncode == 0
else:
    in_link = WORK / "in_link"
    os.symlink(real_dir, in_link, target_is_directory=True)
check("write through an in-root link or junction refused", refused(lambda: open(in_link / "f.txt", "w")))
check("a link pointing outside the root refused", refused(lambda: os.symlink(str(REPO), str(WORK / "out_link"))))
check("reading a key-like file outside the root refused",
      refused(lambda: open(REPO / "coinalyze_key.txt").read()) and refused(lambda: open(REPO / "x.pem").read()))

od_parent = WORK / "od"
od_parent.mkdir()


class EnvOneDrive(LG.SystemProbe):
    def __init__(self, od):
        super().__init__()
        self.env = {"OneDrive": str(od)}


cand = od_parent / "root_in_onedrive"
cand.mkdir()
probs = ISO.root_problems(str(cand), str(od_parent), LG, probe=EnvOneDrive(od_parent))
check("a synthetic root inside a (fake-environment) OneDrive folder is refused", "inside OneDrive" in probs, probs)
probs = ISO.root_problems(str(in_link), str(WORK), LG)
check("a synthetic root that is a symlink/junction is refused", bool(probs), probs)
deep = real_dir / "deeper"
deep.mkdir()
probs = ISO.root_problems(str(in_link / "deeper"), str(in_link), LG)
check("a synthetic root under a linked folder is refused", bool(probs), probs)
check("root control: a plain folder inside its parent is accepted", not ISO.root_problems(sub_root, str(roots), LG),
      ISO.root_problems(sub_root, str(roots), LG))

clean_parent = WORK / "clean"
clean_parent.mkdir()
cr, ct = ISO.create_root(str(clean_parent), LG)
keep = WORK / "keep_target"
keep.mkdir()
(keep / "sentinel.txt").write_text("keep")
(Path(cr) / "a" / "b").mkdir(parents=True)
(Path(cr) / "a" / "b" / "f.txt").write_text("x")
if WIN:
    r_ = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(Path(cr) / "a" / "jlink"), str(keep)], capture_output=True)
    check("[real junction] cleanup setup: a junction inside the root to a folder outside it", r_.returncode == 0, r_.stderr)
    COUNT["junction"] += r_.returncode == 0
else:
    os.symlink(keep, Path(cr) / "a" / "slink", target_is_directory=True)
left = ISO.cleanup_root(cr, ct)
check("cleanup removes the root, removing in-root links as links", not left and not Path(cr).exists(), left)
check("...the link's target and its sentinel survive", (keep / "sentinel.txt").read_text() == "keep")
cr2, ct2 = ISO.create_root(str(clean_parent), LG)
(Path(cr2) / "f.txt").write_text("x")
left = ISO.cleanup_root(cr2, "f" * 32)
check("cleanup with a changed token deletes nothing", left and (Path(cr2) / "f.txt").exists(), left)
cr3, ct3 = ISO.create_root(str(clean_parent), LG)
os.rename(cr3, cr3 + "-old")
os.mkdir(cr3)
shutil.copy2(Path(cr3 + "-old") / ISO.TOKEN_FILE, Path(cr3) / ISO.TOKEN_FILE)
(Path(cr3) / "f.txt").write_text("x")
left = ISO.cleanup_root(cr3, ct3)
check("cleanup of a replaced folder (same token file, new identity) deletes nothing", left and (Path(cr3) / "f.txt").exists(),
      left)

# ---------------------------------------------------------------- 10. review fixes (PR 5 re-review)
# 10a. Windows cmd/fsutil: exact absolute paths, judged the same whatever the child's working folder is
if WIN:
    mt = WORK / "mk_cwd_target"
    mt.mkdir()
    (WORK / "fs_rel").mkdir()
    here = os.getcwd()
    os.chdir(WORK)                                       # this process now works INSIDE the root ...
    try:                                                 # ... while the child command would work in the repository
        check("Windows cwd: mklink with a relative link refused when the child's folder differs from ours",
              refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", "b1_rel_link", str(mt)], cwd=str(REPO),
                                             capture_output=True)))
        check("Windows cwd: mklink with a relative target refused (it would resolve in the child's folder)",
              refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(WORK / "rel_t"), "mk_cwd_target"],
                                             cwd=str(REPO), capture_output=True)))
        check("Windows cwd: fsutil with a relative folder refused",
              refused(lambda: subprocess.run([ISO.FSUTIL_EXE, "file", "setCaseSensitiveInfo", "fs_rel", "enable"],
                                             cwd=str(REPO), capture_output=True)))
    finally:
        os.chdir(here)
    check("Windows cwd: nothing was created in the repository", not (REPO / "b1_rel_link").exists())
    check("mklink with a '..' path refused (not an exact path)",
          refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(WORK) + "\\x\\..\\dd", str(mt)],
                                         capture_output=True)))
    check("mklink with a drive-relative path refused",
          refused(lambda: subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", "\\b1_rooted", str(mt)], capture_output=True)))
    check("cmd started by a bare name (searched for) refused",
          refused(lambda: subprocess.run(["cmd", "/c", "mklink", "/J", str(WORK / "bare"), str(mt)], capture_output=True)))
    check("fsutil started by a bare name refused",
          refused(lambda: subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(WORK / "fs_rel"), "enable"],
                                         capture_output=True)))
    r_ = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(WORK / "abs_ok"), str(mt)], cwd=str(REPO), capture_output=True)
    check("[real junction] control: exact absolute paths work even with the child in another folder",
          r_.returncode == 0 and (WORK / "abs_ok").exists() and not (REPO / "abs_ok").exists(), r_.stderr)
    COUNT["junction"] += r_.returncode == 0
else:
    skip("Windows cmd/fsutil working-folder checks", "not Windows")


# 10b. reads through links: the supplied path AND where it leads are both checked (in-process unit test of the same
# Policy._read the hook uses, over a second synthetic root, so harmless "outside" files can be made)
def dir_link(link, target):
    if WIN:
        r = subprocess.run([ISO.CMD_EXE, "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        ok = r.returncode == 0
        COUNT["junction"] += ok
    else:
        os.symlink(target, link, target_is_directory=True)
        ok = os.path.islink(link)
    check(f"setup: real {'junction' if WIN else 'symlink'} {Path(link).name}", ok)


rd = WORK / "reads"
(rd / "roots").mkdir(parents=True)
sr, st = ISO.create_root(str(rd / "roots"), LG)
P2 = ISO.Policy("child", sr, st, f"{sr}|{st}", ISO.read_root(sr, st))
livef = rd / "livefolder"
livef.mkdir()
(livef / "LIVE_INSTANCE").write_text("synthetic marker, not a real one", encoding="utf-8")
(livef / "data.txt").write_text("x")
(livef / "sub").mkdir()
(livef / "sub" / "deep.txt").write_text("x")
odir = rd / ".openindex"
odir.mkdir()
(odir / "notes.txt").write_text("x")
harm = Path(sr) / "harmless"
harm.mkdir()
(harm / "a.txt").write_text("x")
plain = rd / "plain"
plain.mkdir()
(plain / "p.txt").write_text("x")
dir_link(Path(sr) / "to_live", livef)
dir_link(rd / "outside_link", livef / "sub")          # leads INTO the LIVE folder's subfolder (marker one level up)
dir_link(rd / "outside_od", odir)
dir_link(Path(sr) / "to_od", odir)
(rd / "x").mkdir()
dir_link(rd / "x" / ".openindex", harm)
dir_link(rd / "to_harmless", harm)


def read_refused(path):
    try:
        P2._read(os.path.abspath(str(path)))
        return False
    except PermissionError:
        return True


check("read: a path inside the root that leads into a LIVE folder is refused", read_refused(Path(sr) / "to_live" / "data.txt"))
check("read: a path OUTSIDE the root that leads into a LIVE folder's subfolder is refused",
      read_refused(rd / "outside_link" / "deep.txt"))
check("read: a harmless-looking path OUTSIDE the root that leads into .openindex is refused",
      read_refused(rd / "outside_od" / "notes.txt"))
check("read: a harmless-looking path that leads into .openindex is refused", read_refused(Path(sr) / "to_od" / "notes.txt"))
check("read: a .openindex path is refused even when it leads to a harmless file in the root",
      read_refused(rd / "x" / ".openindex" / "a.txt"))
check("read: the LIVE folder itself (synthetic marker) is refused", read_refused(livef / "data.txt"))
check("read control: a plain file in the root is allowed", not read_refused(harm / "a.txt"))
check("read control: a plain file outside the root (no marker, no key name) is allowed", not read_refused(plain / "p.txt"))
check("read control: a plain path outside the root leading to a plain file in the root is allowed",
      not read_refused(rd / "to_harmless" / "a.txt"))

# 10c. loopback: the destination's address, family and port must match a listener of THIS process
a4 = socket.socket()
a4.bind(("127.0.0.1", 0))
a4.listen()
P = a4.getsockname()[1]
c = socket.socket()
c.settimeout(5)
c.connect(("127.0.0.1", P))
check("loopback control: 127.0.0.1 on our own listener's port is allowed", True)
c.close()
c = socket.socket()
c.settimeout(5)
c.connect(("localhost", P))
check("loopback control: 'localhost' (IPv4) on our own listener's port is allowed", True)
c.close()
try:
    v6 = socket.socket(socket.AF_INET6)
except OSError as e:
    v6 = None
    skip("IPv6 same-port checks", f"no IPv6 sockets here ({e})")
if v6 is not None:
    check("loopback: ::1 on the same port as our IPv4 listener is refused (different address and family)",
          refused(lambda: v6.connect(("::1", P))))
    v6.close()
    ls6, ls6_sent = sentinel_script(
        "import socket, time, pathlib\n"
        "s = socket.socket(socket.AF_INET6)\n"
        "try:\n"
        "    s.bind(('::1', int(sys.argv[2]))); s.listen(); pathlib.Path(sys.argv[3]).write_text('ok')\n"
        "except OSError as e:\n"
        "    pathlib.Path(sys.argv[3]).write_text('no ' + type(e).__name__)\n"
        "t = time.time()\n"
        "while not pathlib.Path(sys.argv[4]).exists() and time.time() - t < 60: time.sleep(0.1)\n")
    st6, done6 = WORK / "v6_state.txt", WORK / "v6_done.txt"
    ch = subprocess.Popen(ISO.python_child_argv(ls6, ls6_sent, P, st6, done6), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)
    t0 = time.time()
    while not st6.exists() and time.time() - t0 < 60 and ch.poll() is None:
        time.sleep(0.1)
    state = st6.read_text() if st6.exists() else "missing"
    if state == "ok":
        check("loopback: a CHILD listens on ::1 at the same port number as our 127.0.0.1 listener", True)
        check("loopback: connecting to the child's ::1 listener is refused (address/family don't match ours)",
              refused(lambda: socket.socket(socket.AF_INET6).connect(("::1", P))))
        c = socket.socket()
        c.settimeout(5)
        c.connect(("127.0.0.1", P))
        check("loopback control: our own 127.0.0.1 listener on that port is still reachable", True)
        c.close()
    else:
        skip("child ::1 listener on the same port", state)
    done6.write_text("done")
    ch.communicate(timeout=60)
a4.close()

# ---------------------------------------------------------------- 11. the activated guard still checks out
try:
    POL.verify()
    ok = True
except Exception as e:                                         # noqa: BLE001
    ok = str(e)
check("this process's guard still verifies at the end (hook, token, proof)", ok is True, ok)
print(f"\n{sum(R)}/{len(R)} passed | real: junction {COUNT['junction']} | skipped {COUNT['skipped']}")
raise SystemExit(0 if all(R) else 1)
