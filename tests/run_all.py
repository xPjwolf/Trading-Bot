"""Run every test file and report. Exit code is non-zero if anything fails (that's what GitHub checks).

    python tests/run_all.py       # quiet: only failures + one total line (saves reading/tokens)
    python tests/run_all.py -v    # one line per test file
"""
import re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERBOSE = "-v" in sys.argv[1:]
files = sorted(HERE.glob("test_*.py"))
start = time.time()
bad, total_pass, total = [], 0, 0
for f in files:
    t = time.time()
    r = subprocess.run([sys.executable, f.name], cwd=HERE, capture_output=True, text=True, timeout=1800)
    out = (r.stdout + r.stderr).strip().splitlines()
    so = r.stdout.strip().splitlines()                # the result line is the last line the test PRINTS
    last = next((l for l in reversed(so) if l.strip()), "") or next((l for l in reversed(out) if l.strip()), "")
    m = re.search(r"(\d+)/(\d+) passed", last)
    ok = r.returncode == 0 and ((m and m.group(1) == m.group(2)) or "ALL OK" in last)
    if m:
        total_pass += int(m.group(1)); total += int(m.group(2))
    if VERBOSE or not ok:
        print(f"{'PASS' if ok else 'FAIL'}  {f.name:<24} {last.strip()[:70]}  ({time.time() - t:.0f}s)", flush=True)
    if not ok:
        bad.append(f.name)
        print("\n".join("      " + l for l in out if l.startswith("FAIL") or "Error" in l or "Traceback" in l)[:4000])
print(f"{'' if not (VERBOSE or bad) else chr(10)}{len(files) - len(bad)}/{len(files)} test files passed ({total_pass}/{total} checks) in {time.time() - start:.0f}s")
sys.exit(1 if bad else 0)
