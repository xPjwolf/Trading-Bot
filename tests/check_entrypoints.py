"""CI-only startup-failure checks (Phase 7, PR B1). Run ONCE by its own GitHub Actions workflow step, before the tests:

    python tests/check_entrypoints.py

It refuses being imported, refuses to run outside GitHub Actions or under the guarded runner, and never starts a copy
of itself (every program start goes through _run(), which refuses any argument naming this file). Everything it
builds lives in a fresh folder under RUNNER_TEMP. What it shows, on Ubuntu and Windows:
  1. inventory: tests/_guard/inventory.md matches the checkout (every Python file under tests/ and dev/test_*.py
     classified, nothing stale, each file's real first statements match its class, run_all only runs G/I files);
  2. bootstrap (A1): F1 guard can't load, F2 guard fails to activate (forged token, missing root, root through a
     symlink/junction), F3 bad bootstrap call -> exit 97, guard line, the target's first statement never ran;
     C1 control (a root made and validated by _isolation, valid token) -> the target ran;
  3. runner (A2) in a real local clone whose tests are replaced by sentinel tests: R1 gate failures and R2 unsafe
     RUNNER_TEMP -> exit 2, no test started, no synthetic root; RC control -> both sentinel tests ran and passed;
  4. per entry (A3 step 6): every G/I/U/S file, with a sentinel inserted right AFTER its guard, run directly ->
     exit 2 (and through the bootstrap with a forged token -> 97), sentinel absent, no project or third-party module
     imported (-X importtime); controls with the sentinel BEFORE the guard prove the method sees execution."""
import os
import sys

if __name__ != "__main__":
    raise ImportError("tests/check_entrypoints.py is a CI workflow step, not a module: it refuses being imported.")

import ast                                             # noqa: E402
import importlib.util                                  # noqa: E402
import secrets                                         # noqa: E402
import shutil                                          # noqa: E402
import subprocess                                      # noqa: E402

TESTS = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))
REPO = os.path.dirname(TESTS)
WIN = sys.platform == "win32"
ENV = "TRADING_BOT_TEST_GUARD"
R = []


def refuse(msg):
    print(f"Refused: {msg}", file=sys.stderr)
    sys.exit(2)


if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("CI") != "true":
    refuse("check_entrypoints.py runs only as its GitHub Actions workflow step.")
if ENV in os.environ:
    refuse("check_entrypoints.py must not run under the guarded test runner.")
RT = os.environ.get("RUNNER_TEMP") or ""
if not os.path.isabs(RT) or not os.path.isdir(RT):
    refuse("RUNNER_TEMP is missing.")

_spec = importlib.util.spec_from_file_location("_isolation", os.path.join(TESTS, "_isolation.py"))
ISO = importlib.util.module_from_spec(_spec)
sys.modules["_isolation"] = ISO
_spec.loader.exec_module(ISO)
LG = ISO.live_guard()


def check(name, cond, info=""):
    R.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name, info if not cond else "", flush=True)


def _run(argv, env=None, cwd=None, timeout=600):
    """The only way this checker starts a program. It never starts itself."""
    if any("check_entrypoints" in os.fspath(a) for a in argv):
        raise SystemExit("check_entrypoints.py never starts a copy of itself")
    return subprocess.run([os.fspath(a) for a in argv], env=env, cwd=cwd, capture_output=True, text=True,
                          errors="replace", timeout=timeout)


def base_env(**kw):
    e = {k: v for k, v in os.environ.items() if k != ENV}
    for k, v in kw.items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    return e


def make_link(link, target):
    """A real symlink (Linux) or a real mklink /J junction (Windows). A failure is a FAIL, never a skip."""
    if WIN:
        r = _run([ISO.CMD_EXE, "/c", "mklink", "/J", link, target])
        ok = r.returncode == 0
    else:
        os.symlink(target, link, target_is_directory=True)
        ok = os.path.islink(link)
    check(f"setup: real {'junction (mklink /J)' if WIN else 'symlink'} created", ok)
    return ok


def found_sentinels(folder, marker):
    out = []
    for d, _, files in os.walk(folder):
        out += [os.path.join(d, f) for f in files if marker in f]
    return out


W = os.path.join(RT, "entrypoints-" + secrets.token_hex(6))
os.mkdir(W)
GUARD_LINE = "test guard failed to activate"

# ---------------------------------------------------------------- 1. inventory reconciliation (A3 steps 1-5)
inv = ISO.load_inventory(REPO)
probs = ISO.inventory_problems(REPO)
for p in probs:
    print("      " + p)
check(f"inventory: {len(inv)} entries reconciled with the checkout (unclassified, stale, wrong class, run_all G/I)",
      not probs and len(inv) == 64, f"{len(probs)} problem(s), {len(inv)} entries")

# ---------------------------------------------------------------- 2. bootstrap failure cases (A1) + control C1
A1 = os.path.join(W, "a1")
os.mkdir(A1)
SENT_PY = os.path.join(A1, "sentinel.py")
with open(SENT_PY, "w", encoding="utf-8") as f:
    f.write("import sys\nopen(sys.argv[1], 'w').write('sentinel-ran')\n")
os.mkdir(os.path.join(A1, "roots"))
root, token = ISO.create_root(os.path.join(A1, "roots"), LG)
good_env = ISO.child_env(root, token, base_env())
N = [0]


def sentinel_path():
    N[0] += 1
    return os.path.join(root, f"a1-sentinel-{N[0]}.txt")


def expect_97(name, argv, env, sent):
    r = _run(argv, env=env)
    check(f"{name}: exit 97", r.returncode == 97, (r.returncode, r.stderr[-300:]))
    check(f"{name}: stderr has the guard line, stdout is empty", GUARD_LINE in r.stderr and not r.stdout.strip(),
          (r.stdout[-200:], r.stderr[-200:]))
    check(f"{name}: the target's first statement never ran (sentinel absent)", not os.path.exists(sent))


s = sentinel_path()
r = _run([sys.executable, ISO.BOOTSTRAP, SENT_PY, s], env=good_env)
ran = os.path.exists(s) and open(s, encoding="utf-8").read() == "sentinel-ran"
check("C1 control: real bootstrap, root made and validated by _isolation, valid token -> exit 0", r.returncode == 0,
      (r.returncode, r.stderr[-300:]))
check("C1 control: the sentinel was written with the expected content", ran)
check("C1 control: the child left its proof file",
      os.path.isfile(os.path.join(root, "proofs", ISO.proof_key(SENT_PY, [s]))))

f1 = os.path.join(W, "f1", "tests", "_guard")
os.makedirs(f1)
shutil.copy2(ISO.BOOTSTRAP, os.path.join(f1, "bootstrap.py"))
check("F1 setup: the bootstrap copy is byte-identical (SHA-256)",
      ISO._sha256(os.path.join(f1, "bootstrap.py")) == ISO._sha256(ISO.BOOTSTRAP))
s = sentinel_path()
expect_97("F1 guard can't load (no _isolation.py next to the bootstrap)",
          [sys.executable, os.path.join(f1, "bootstrap.py"), SENT_PY, s], good_env, s)
f1b = os.path.join(W, "f1b", "tests", "_guard")
os.makedirs(f1b)
shutil.copy2(ISO.BOOTSTRAP, os.path.join(f1b, "bootstrap.py"))
with open(os.path.join(W, "f1b", "tests", "_isolation.py"), "w", encoding="utf-8") as f:
    f.write("raise RuntimeError('synthetic: the guard module fails at import')\n")
s = sentinel_path()
expect_97("F1 guard can't load (_isolation.py raises at import)",
          [sys.executable, os.path.join(f1b, "bootstrap.py"), SENT_PY, s], good_env, s)

s = sentinel_path()
expect_97("F2 forged token (valid root, wrong token)", [sys.executable, ISO.BOOTSTRAP, SENT_PY, s],
          {**good_env, ENV: f"{root}|{secrets.token_hex(16)}"}, s)
s = sentinel_path()
expect_97("F2 a root that doesn't exist", [sys.executable, ISO.BOOTSTRAP, SENT_PY, s],
          {**good_env, ENV: f"{os.path.join(W, 'no-such-root')}|{token}"}, s)
link = os.path.join(A1, "root-link")
if make_link(link, root):
    s = sentinel_path()
    expect_97(f"F2 a root reached through a {'junction' if WIN else 'symlink'}", [sys.executable, ISO.BOOTSTRAP,
                                                                                SENT_PY, s],
              {**good_env, ENV: f"{link}|{token}"}, s)
s = sentinel_path()
expect_97("F2 no guard record at all", [sys.executable, ISO.BOOTSTRAP, SENT_PY, s], base_env(), s)
s = sentinel_path()
expect_97("F3 no target", [sys.executable, ISO.BOOTSTRAP], good_env, s)
r = _run([sys.executable, ISO.BOOTSTRAP, "sentinel.py", s], env=good_env, cwd=A1)
check("F3 a relative target: exit 97, sentinel absent", r.returncode == 97 and GUARD_LINE in r.stderr
      and not os.path.exists(s), (r.returncode, r.stderr[-200:]))
not_py = os.path.join(A1, "sentinel.txt")
shutil.copy2(SENT_PY, not_py)
expect_97("F3 a non-.py target", [sys.executable, ISO.BOOTSTRAP, not_py, s], good_env, s)

# ---------------------------------------------------------------- 3. a real local clone of the checkout
CLONE = os.path.join(W, "clone")
r = _run(["git", "clone", "--quiet", "--local", REPO, CLONE])
same = r.returncode == 0 and all(
    os.path.isfile(os.path.join(CLONE, x)) and ISO._sha256(os.path.join(CLONE, x)) == ISO._sha256(os.path.join(REPO, x))
    for x in ("tests/_isolation.py", "tests/_guard/bootstrap.py", "tests/run_all.py", "tests/_setup.py", "live_guard.py"))
check("setup: a real local Git clone of this checkout (same guard files)", same, r.stderr[-300:])
CT = os.path.join(CLONE, "tests")

# ---------------------------------------------------------------- 4. per-entry sentinel evidence (A3 step 6)
S6 = os.path.join(W, "s6")
os.mkdir(S6)
empty = os.path.join(S6, "empty.py")
open(empty, "w").close()


def imported(stderr):
    names = set()
    for line in stderr.splitlines():
        if line.startswith("import time:") and "|" in line:
            n = line.rsplit("|", 1)[1].strip()
            if n and n != "imported package":
                names.add(n.split(".")[0])
    return names


BASELINE = imported(_run([sys.executable, "-X", "importtime", empty], env=base_env()).stderr)
ALLOWED = set(sys.stdlib_module_names) | BASELINE | {"_isolation", "_setup", "_ui_blocked", "live_guard"}
check("setup: the -X importtime baseline was read", bool(BASELINE), sorted(BASELINE)[:5])


def guard_statement(path, cls):
    """The guard statement's (end line) in the file, by class."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    body = ISO._body(tree)
    if cls in ("I",) or (cls == "S" and path.endswith("_setup.py")):
        return body[1]
    if cls == "U":
        return body[0]
    if cls == "G":
        return next(s for s in body if ISO._is_import_of(s, "_setup"))
    return body[-1]                                    # S: _isolation (the __main__ refusal) / _ui_blocked (os._exit)


def with_sentinel(src, stmt, sent, before):
    lines = src.splitlines(keepends=True)
    add = f"open({sent!r}, 'w').write('ran')  # sentinel\n"
    at = stmt.lineno - 1 if before else stmt.end_lineno
    return "".join(lines[:at] + [add] + lines[at:])


forged_env = {**good_env, ENV: f"{root}|{secrets.token_hex(16)}"}
CLASSES = sorted(inv.items())
controls_done = set()
for rel, cls in CLASSES:
    if cls == "D":
        print(f"SKIP {rel}: deferred to PR C")
        continue
    if cls == "C":
        print(f"INFO {rel}: never run here (it may only run as its workflow step; the import refusal is checked "
              f"in tests/test_isolation.py)")
        continue
    if cls == "R":
        print(f"INFO {rel}: covered by the R1/R2/RC runner cases below")
        continue
    path = os.path.join(CLONE, *rel.split("/"))
    if cls == "B":
        s = os.path.join(S6, "bootstrap-direct.txt")
        r = _run([sys.executable, path, SENT_PY, s], env=base_env())
        check(f"{rel} [B] run directly with the CI variables but no guard record: exit 97, sentinel absent",
              r.returncode == 97 and GUARD_LINE in r.stderr and not os.path.exists(s), (r.returncode, r.stderr[-200:]))
        continue
    original = open(path, encoding="utf-8").read()
    stmt = guard_statement(path, cls)
    name = rel.replace("/", "_")
    try:
        s = os.path.join(S6, name + ".after")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(with_sentinel(original, stmt, s, before=False))
        r = _run([sys.executable, "-X", "importtime", path], env=base_env(), cwd=CT)
        extra = sorted(imported(r.stderr) - ALLOWED)
        check(f"{rel} [{cls}] direct run: exit 2, sentinel after the guard absent, no project/third-party import",
              r.returncode == 2 and not os.path.exists(s) and not extra,
              (r.returncode, extra[:6], [l for l in r.stderr.splitlines() if not l.startswith("import time")][-2:]))
        if cls in ("G", "I", "U"):
            r = _run([sys.executable, os.path.join(CT, "_guard", "bootstrap.py"), path], env=forged_env, cwd=CT)
            check(f"{rel} [{cls}] through the bootstrap with a forged token: exit 97, sentinel absent",
                  r.returncode == 97 and GUARD_LINE in r.stderr and not os.path.exists(s), (r.returncode, r.stderr[-200:]))
        if cls in ("G", "I", "U") and cls not in controls_done:
            controls_done.add(cls)
            sb = os.path.join(S6, name + ".before")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(with_sentinel(original, stmt, sb, before=True))
            r = _run([sys.executable, path], env=base_env(), cwd=CT)
            check(f"control {rel} [{cls}]: the same sentinel placed BEFORE the guard is written (the method detects "
                  f"execution)", os.path.exists(sb), (r.returncode, r.stderr[-200:]))
    finally:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(original)
check("per-entry controls ran for classes G, I and U", controls_done == {"G", "I", "U"}, sorted(controls_done))
check("clone restored after the per-entry checks",
      all(ISO._sha256(os.path.join(CLONE, *k.split("/"))) == ISO._sha256(os.path.join(REPO, *k.split("/")))
          for k, c in CLASSES if c != "D"))

# ---------------------------------------------------------------- 5. the runner in the clone: R1, R2, RC (A2)
for f in os.listdir(CT):
    if f.startswith("test_") and f.endswith(".py"):
        os.remove(os.path.join(CT, f))
RC_BODY = '''
import os
root = os.environ["TRADING_BOT_TEST_GUARD"].split("|")[0]
p = os.path.join(root, "rc-sentinel-{kind}.txt")
open(p, "w").write("ran")
ok = open(p).read() == "ran" and os.path.dirname(p) == root
print(("PASS " if ok else "FAIL ") + "sentinel written inside the synthetic root")
print(f"\\nSENTINEL-RAN {kind} {{int(ok)}}/1 passed")
raise SystemExit(0 if ok else 1)
'''
with open(os.path.join(CT, "test_000_sentinel.py"), "w", encoding="utf-8") as f:
    f.write("import _isolation; _isolation.ensure_active()  # noqa\n" + RC_BODY.format(kind="I"))
with open(os.path.join(CT, "test_001_sentinel_g.py"), "w", encoding="utf-8") as f:
    f.write("import _setup  # noqa\n" + RC_BODY.format(kind="G"))
RTD = os.path.join(W, "rt")
os.mkdir(RTD)
RUN_ALL = os.path.join(CT, "run_all.py")
rc_env = base_env(GITHUB_WORKSPACE=CLONE, RUNNER_TEMP=RTD)


def roots_in(folder):
    return [n for n in os.listdir(folder) if n.startswith(ISO.ROOT_PREFIX)] if os.path.isdir(folder) else []


def expect_refused(name, env):
    before = roots_in(RTD)
    r = _run([sys.executable, RUN_ALL, "-v"], env=env, cwd=CLONE)
    check(f"{name}: exit 2", r.returncode == 2, (r.returncode, (r.stdout + r.stderr)[-300:]))
    check(f"{name}: no test started (no SENTINEL-RAN, no sentinel file anywhere under the check's folder)",
          "SENTINEL-RAN" not in r.stdout and not found_sentinels(W, "rc-sentinel"))
    check(f"{name}: no synthetic root created", roots_in(RTD) == before, roots_in(RTD))


expect_refused("R1 GITHUB_ACTIONS removed", base_env(GITHUB_WORKSPACE=CLONE, RUNNER_TEMP=RTD, GITHUB_ACTIONS=None))
expect_refused("R1 GITHUB_WORKSPACE inconsistent (points at the original checkout)",
               base_env(GITHUB_WORKSPACE=REPO, RUNNER_TEMP=RTD))
expect_refused("R1 RUNNER_TEMP removed", base_env(GITHUB_WORKSPACE=CLONE, RUNNER_TEMP=None))
rt_link = os.path.join(W, "rt-link")
if make_link(rt_link, RTD):
    expect_refused(f"R2 RUNNER_TEMP is a {'junction' if WIN else 'symlink'}",
                   base_env(GITHUB_WORKSPACE=CLONE, RUNNER_TEMP=rt_link))
rt_in = os.path.join(CLONE, "rt-inside")
os.mkdir(rt_in)
expect_refused("R2 RUNNER_TEMP inside the clone", base_env(GITHUB_WORKSPACE=CLONE, RUNNER_TEMP=rt_in))
r = _run([sys.executable, RUN_ALL, "-v"], env=rc_env, cwd=CLONE)
out = r.stdout + r.stderr
check("RC control: valid environment -> exit 0", r.returncode == 0, out[-600:])
check("RC control: both sentinel tests ran (SENTINEL-RAN I and G) and passed their own in-root check",
      "2/2 test files passed (2/2 checks)" in r.stdout and "SENTINEL-RAN I 1/1 passed" in r.stdout
      and "SENTINEL-RAN G 1/1 passed" in r.stdout, out[-600:])
check("RC control: the synthetic root was cleaned up afterwards", not roots_in(RTD), roots_in(RTD))
print(r.stdout.strip())

print(f"\n{sum(R)}/{len(R)} passed")
sys.exit(0 if all(R) else 1)
