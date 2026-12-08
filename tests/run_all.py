"""Run every test file and report. Exit code is non-zero if anything fails (that's what GitHub checks).

    python tests/run_all.py
"""
import re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
files = sorted(HERE.glob("test_*.py"))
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
    print(f"{'PASS' if ok else 'FAIL'}  {f.name:<24} {last.strip()[:70]}  ({time.time() - t:.0f}s)")
    if not ok:
        bad.append(f.name)
        print("\n".join("      " + l for l in out if l.startswith("FAIL") or "Error" in l or "Traceback" in l)[:4000])
print(f"\n{len(files) - len(bad)}/{len(files)} test files passed ({total_pass}/{total} checks)")
sys.exit(1 if bad else 0)
