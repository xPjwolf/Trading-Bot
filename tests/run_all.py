"""Run every test file and report. Exit code is non-zero if anything fails (that's what GitHub checks).

    python tests/run_all.py       # quiet: only failures + one total line (saves reading/tokens)
    python tests/run_all.py -v    # one line per test file

GitHub Actions only (Phase 7 PR B1): before any test starts, the guard checks that this is a DEV checkout running in
a consistent GitHub Actions job, makes a throwaway synthetic folder under RUNNER_TEMP and installs the audit hook;
anything wrong -> exit 2 with nothing started. Each test runs through tests/_guard/bootstrap.py and counts as passed
only if it exits 0, prints a complete "N/M passed" (or ALL OK) line AND left its proof file. See tests/_isolation.py.
"""
import importlib.util, os, re, sys, time

try:                                                   # first: load the guard by its fixed path
    _spec = importlib.util.spec_from_file_location(
        "_isolation", os.path.join(os.path.dirname(os.path.realpath(os.path.abspath(__file__))), "_isolation.py"))
    _iso = importlib.util.module_from_spec(_spec)
    sys.modules["_isolation"] = _iso
    _spec.loader.exec_module(_iso)
except BaseException as e:                             # noqa: BLE001  (any load failure refuses)
    sys.stderr.write(f"Refused: the test guard could not be loaded ({type(e).__name__}: {e})\n")
    sys.exit(2)

try:
    runner = _iso.activate_runner()
    runner.verify()
except Exception as e:                                 # noqa: BLE001
    sys.stderr.write(f"Refused: {e}\n")
    sys.exit(2)

VERBOSE = "-v" in sys.argv[1:]
files = _iso.discover_tests()
start = time.time()
bad, total_pass, total = [], 0, 0
for f in files:
    t = time.time()
    name = os.path.basename(f)
    try:
        rc, so_text, se_text, proof = runner.launch(f)
    except Exception as e:                             # noqa: BLE001  (guard refused the launch: nothing started)
        rc, so_text, se_text, proof = None, "", f"Refused by the test guard: {e}", False
    out = (so_text + se_text).strip().splitlines()
    so = so_text.strip().splitlines()                  # the result line is the last line the test PRINTS
    last = next((l for l in reversed(so) if l.strip()), "") or next((l for l in reversed(out) if l.strip()), "")
    m = re.search(r"(\d+)/(\d+) passed", last)
    ok = rc == 0 and proof and ((m and m.group(1) == m.group(2)) or "ALL OK" in last)
    if m:
        total_pass += int(m.group(1)); total += int(m.group(2))
    if VERBOSE or not ok:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<24} {last.strip()[:70]}  ({time.time() - t:.0f}s)", flush=True)
    if not ok:
        bad.append(name)
        if rc == 0 and not proof:
            out.append("FAIL  no proof file: the test guard did not activate in this process")
        print("\n".join("      " + l for l in out if l.startswith("FAIL") or "Error" in l or "Traceback" in l
                        or "Refused" in l or "test guard" in l)[:4000])
print(f"{'' if not (VERBOSE or bad) else chr(10)}{len(files) - len(bad)}/{len(files)} test files passed ({total_pass}/{total} checks) in {time.time() - start:.0f}s")
left = runner.cleanup()
for p in left:
    print(f"cleanup: {p}", file=sys.stderr)
sys.exit(1 if bad else 0)
