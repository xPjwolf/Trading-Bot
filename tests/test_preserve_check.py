"""dev/preserve_check.py (Phase C1): read-only preservation check of a snapshot COPY of data/. Synthetic only: every
snapshot here is built in a throwaway folder (fake candles, order books, futures, paper accounts, memory files);
nothing real is read. Covers a healthy snapshot, missing and damaged files, an interrupted JSONL tail, the refusals
(live-looking folder, report inside the snapshot, existing report) and that the snapshot is never changed."""
import _setup  # noqa: F401
import hashlib, json, os, shutil, sys, tempfile
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dev"))
import preserve_check as PC  # noqa: E402

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)
quiet = lambda *a: None

BASE = Path(os.path.realpath(tempfile.mkdtemp(prefix="preserve_check_")))
T0 = 1_765_000_000_000


def state(d):
    """Everything about a folder a check could change: every entry, and each file's size, mtime and SHA-256."""
    out = {}
    for p in sorted(Path(d).rglob("*")):
        rel = p.relative_to(d).as_posix()
        if p.is_file() and not p.is_symlink():
            st = p.stat()
            out[rel] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        else:
            out[rel] = "dir" if p.is_dir() else "other"
    return out


def candles(n, start=T0, step=300_000):
    return pd.DataFrame({"timestamp": [start + i * step for i in range(n)], "open": 1.0, "high": 2.0, "low": 0.5,
                         "close": 1.5, "volume": 10.0})


def healthy(name):
    d = BASE / name / "data"
    (d / "paper").mkdir(parents=True)
    candles(288).to_parquet(d / "coinbase_BTC-USD_5m.parquet", index=False)
    candles(24, step=3_600_000).to_parquet(d / "coinbase_BTC-USD_1h.parquet", index=False)
    ob = d / "orderbook" / "coinbase_BTC-USD"; ob.mkdir(parents=True)
    for h in ("2026-12-06_20", "2026-12-06_21"):
        pd.DataFrame({"ts": [T0, T0, T0 + 5000], "side": [1, 2, 1], "price": [100.0, 101.0, 100.5],
                      "size": [1.0, 2.0, 3.0]}).to_parquet(ob / f"{h}.parquet", index=False)
    rol = d / "orderbook" / "coinbase_BTC-USD_5m"; rol.mkdir()
    pd.DataFrame({"ts": [T0], "bucket": [100.0], "bid": [1.0], "ask": [2.0]}).to_parquet(rol / "2026-12-06_20.parquet", index=False)
    fu = d / "futures" / "BTC" / "delta"; fu.mkdir(parents=True)
    pd.DataFrame({"t": [T0, T0, T0 + 300_000], "symbol": ["BTCUSDT_PERP.A", "BTCUSD_PERP.0", "BTCUSDT_PERP.A"],
                  "delta": [1.0, 0.5, -2.0]}).to_parquet(fu / "5m.parquet", index=False)   # one row per time per market
    trade = lambda i: {"coin": "BTC", "setup": "REVERSAL", "side": "long", "entry": 100.0 + i, "rules_ver": "abc123"}
    (d / "paper" / "project_account.json").write_text(json.dumps(dict(
        equity=10_100.0, start=10_000.0, open=[trade(9)], closed=[trade(4), trade(5)], archived=3, versions={"abc123": T0})))
    (d / "paper" / "project_account_archive.jsonl").write_text("".join(json.dumps(trade(i)) + "\n" for i in range(3)))
    sh = lambda i: {"coin": "BTC", "setup": "REVERSAL", "side": "short", "time": T0 + i, "entry": 1.0}
    (d / "paper" / "project_account_shadows.jsonl").write_text("".join(json.dumps(sh(i)) + "\n" for i in range(2)))
    (d / "paper" / "project_account_shadows_open.json").write_text(json.dumps([sh(7)]))
    dec = {"bot": "b4", "trade": "1-REVERSAL-long", "t": T0, "action": "stop_to_be", "kind": "stop_to_be"}
    (d / "paper" / "project_account_decisions.jsonl").write_text(json.dumps(dec) + "\n")
    (d / "paper" / "project_account_decisions_open.json").write_text("[]")
    (d / "paper" / "project_account_brain.json").write_text(json.dumps({"stage": "learning"}))
    (d / "coins.json").write_text(json.dumps({"BTC": {"bucket": 25}}))
    (d / "coinalyze_key.txt").write_text("SYNTHETIC-NOT-A-KEY")        # must be skipped, never opened or named
    return d


def run(snap, name):
    out = BASE / "reports" / f"{name}.json"
    said = []
    rc = PC.main([str(snap), "--out", str(out)], say=said.append)
    rep = json.loads(out.read_text()) if out.exists() else None
    return rc, rep, said


def rec(rep, path):
    return next((f for f in rep["files"] if f["path"] == path), None)


def problems(rep, path):
    f = rec(rep, path)
    return " | ".join(f["problems"]) if f else ""


def cross(rep, needle):
    return any(needle in c["problem"] for c in rep["cross_file"])


# ---------------------------------------------------------------- 1. healthy snapshot
snap = healthy("healthy")
before = state(snap)
rc, rep, said = run(snap, "healthy")
check("healthy: exit 0 and ok", rc == 0 and rep and rep["ok"], (rc, said[-3:]))
check("healthy: no file findings, no cross-file findings", rep["totals"]["files_with_findings"] == 0 and not rep["cross_file"],
      [(f["path"], f["problems"]) for f in rep["files"] if f["problems"]] + rep["cross_file"])
check("healthy: every non-key file inventoried (14 files)", rep["totals"]["files"] == 14, rep["totals"])
check("healthy: SHA-256 of each file matches the bytes",
      all(f["sha256"] == hashlib.sha256((snap / f["path"]).read_bytes()).hexdigest() for f in rep["files"]))
check("healthy: sizes match", all(f["size"] == (snap / f["path"]).stat().st_size for f in rep["files"]))
check("healthy: parquet row counts (288 candles, 3 book rows, 3 futures rows)",
      rec(rep, "coinbase_BTC-USD_5m.parquet")["records"] == 288
      and rec(rep, "orderbook/coinbase_BTC-USD/2026-12-06_20.parquet")["records"] == 3
      and rec(rep, "futures/BTC/delta/5m.parquet")["records"] == 3)
check("healthy: a book time repeated per price level, and a futures time repeated per market, are not duplicates",
      not problems(rep, "orderbook/coinbase_BTC-USD/2026-12-06_20.parquet") and not problems(rep, "futures/BTC/delta/5m.parquet"))
acct = rec(rep, "paper/project_account.json")
check("healthy: account counted (1 open, 2 closed in file, 3 archived)",
      acct["account"] == {"open": 1, "closed_in_file": 2, "archived": 3} and acct["records"] == 3, acct.get("account"))
check("healthy: JSONL line counts (3 archived trades, 2 shadows, 1 decision)",
      rec(rep, "paper/project_account_archive.jsonl")["records"] == 3
      and rec(rep, "paper/project_account_shadows.jsonl")["records"] == 2
      and rec(rep, "paper/project_account_decisions.jsonl")["records"] == 1)
check("healthy: families recorded", rec(rep, "coinbase_BTC-USD_5m.parquet")["family"] == "candles"
      and rec(rep, "orderbook/coinbase_BTC-USD/2026-12-06_20.parquet")["family"] == "orderbook")
text = json.dumps(rep)
check("key-like file: counted, never named, hashed or read into the report",
      rep["totals"]["key_like_files_skipped"] == 1 and "coinalyze" not in text and "SYNTHETIC-NOT-A-KEY" not in text)
check("the report says what it can NOT establish", "completeness versus the live folder" in rep["not_established"]
      and "accuracy of the values" in rep["not_established"])
check("healthy: snapshot untouched (same entries, sizes, mtimes, hashes; nothing added)", state(snap) == before)
rc2, rep2, _ = run(snap, "healthy_again")
check("same snapshot checked twice -> same manifest", rc2 == 0 and rep2["manifest_sha256"] == rep["manifest_sha256"])

# ---------------------------------------------------------------- 2. missing and damaged files
dmg = BASE / "damaged" / "data"
shutil.copytree(snap, dmg)
(dmg / "paper" / "project_account_archive.jsonl").unlink()                          # missing archive
whole = (dmg / "coinbase_BTC-USD_1h.parquet").read_bytes()
(dmg / "coinbase_BTC-USD_1h.parquet").write_bytes(whole[: len(whole) // 2])         # cut short by a crash
(dmg / "coins.json").write_bytes(b"")                                                # empty
(dmg / "paper" / "project_account_brain.json").write_text('{"stage": "learn')       # unreadable JSON
bad_t = candles(5); bad_t.loc[3, "timestamp"] = bad_t.loc[1, "timestamp"]
(dmg / "futures" / "BTC" / "oi").mkdir()
bad_t.to_parquet(dmg / "futures" / "BTC" / "oi" / "1m.parquet", index=False)      # duplicate + out-of-order times
(dmg / "paper" / "project_account.json.tmp").write_text("{}")                        # leftover temporary file
sh7 = json.loads((dmg / "paper" / "project_account_shadows_open.json").read_text())[0]
with open(dmg / "paper" / "project_account_shadows.jsonl", "a") as f:                # open entry also finished
    f.write(json.dumps(sh7) + "\n")
pd.DataFrame({"ts": [T0], "price": [1.0]}).to_parquet(dmg / "orderbook" / "coinbase_BTC-USD" / "2026-12-06_22.parquet",
                                                      index=False)                   # another column set
before = state(dmg)
rc, rep, said = run(dmg, "damaged")
check("damaged: exit 1 and not ok", rc == 1 and not rep["ok"], rc)
check("damaged: missing archive found (3 archived trades missing)", cross(rep, "3 archived trade(s) but the archive holds 0"),
      rep["cross_file"])
check("damaged: cut-short parquet is unreadable", "unreadable parquet" in problems(rep, "coinbase_BTC-USD_1h.parquet"))
check("damaged: empty JSON found", "empty file" in problems(rep, "coins.json"))
check("damaged: unreadable JSON found", "unreadable JSON" in problems(rep, "paper/project_account_brain.json"))
p = problems(rep, "futures/BTC/oi/1m.parquet")
check("damaged: out-of-order and duplicate times found", "not in time order" in p and "1 duplicate time" in p, p)
check("damaged: leftover .tmp found", "leftover temporary file" in problems(rep, "paper/project_account.json.tmp"))
check("damaged: open shadow also in the finished file found", cross(rep, "1 open entry is also in the finished file"))
check("damaged: different column sets in one folder found", cross(rep, "2 different column sets"), rep["cross_file"])
check("damaged: unreadable count = cut parquet + empty JSON + bad JSON", rep["totals"]["unreadable"] == 3, rep["totals"])
check("damaged: every finding also printed", any("unreadable parquet" in s for s in said) and any("archived" in s for s in said))
check("damaged: snapshot untouched", state(dmg) == before)

# archive longer than the account says (leftovers of an interrupted save)
lft = BASE / "leftover" / "data"
shutil.copytree(snap, lft)
with open(lft / "paper" / "project_account_archive.jsonl", "a") as f:
    f.write(json.dumps({"coin": "BTC", "setup": "X", "side": "long"}) + "\n")
rc, rep, _ = run(lft, "leftover")
check("archive with extra lines -> reported as leftovers the terminal trims", rc == 1 and cross(rep, "1 line(s) past the account's archived count"))

# ---------------------------------------------------------------- 3. interrupted JSONL tail
cut = BASE / "interrupted" / "data"
shutil.copytree(snap, cut)
with open(cut / "paper" / "project_account_shadows.jsonl", "a") as f:
    f.write('{"coin": "BTC", "setup": "REVER')                                       # the PC stopped mid-append
with open(cut / "paper" / "project_account_decisions.jsonl", "a") as f:
    f.write('{"bot": "b4"}')                                                         # complete JSON but no newline
before = state(cut)
rc, rep, said = run(cut, "interrupted")
f = rec(rep, "paper/project_account_shadows.jsonl")
check("interrupted tail: flagged, not ok, exit 1", rc == 1 and f.get("interrupted_tail") and not rep["ok"])
check("interrupted tail: the 2 complete lines still counted, the cut line not", f["records"] == 2 and f["bad_lines"] == 1, f)
check("interrupted tail: worded as an interrupted append, not as damage",
      "interrupted tail" in problems(rep, "paper/project_account_shadows.jsonl")
      and "before the last line" not in problems(rep, "paper/project_account_shadows.jsonl"))
g = rec(rep, "paper/project_account_decisions.jsonl")
check("unterminated last line that happens to parse: still an interrupted tail, not counted",
      g.get("interrupted_tail") and g["records"] == 1, g)
check("interrupted tail: totals count 2 files", rep["totals"]["interrupted_tails"] == 2, rep["totals"])
check("interrupted tail: snapshot untouched (nothing trimmed or repaired)", state(cut) == before)
mid = BASE / "middle" / "data"
shutil.copytree(snap, mid)
lines = (mid / "paper" / "project_account_archive.jsonl").read_text().splitlines()
lines[1] = lines[1][:10]
(mid / "paper" / "project_account_archive.jsonl").write_text("\n".join(lines) + "\n")
rc, rep, _ = run(mid, "middle")
p = problems(rep, "paper/project_account_archive.jsonl")
check("a damaged line in the middle is damage, not an interrupted tail",
      "1 unreadable line(s) before the last line" in p and not rec(rep, "paper/project_account_archive.jsonl").get("interrupted_tail"), p)

# ---------------------------------------------------------------- 4. refusals (exit 2, nothing written)
live = BASE / "looks_live"; shutil.copytree(snap, live / "data")
(live / PC.MARKER).write_text("")
out = BASE / "reports" / "live.json"
said = []
check("a folder under a LIVE_INSTANCE marker is refused", PC.main([str(live / "data"), "--out", str(out)], say=said.append) == 2
      and not out.exists() and "live terminal folder" in " ".join(said), said)
said = []
inside = snap / "report.json"
before = state(snap)
check("a report path inside the snapshot is refused", PC.main([str(snap), "--out", str(inside)], say=said.append) == 2
      and not inside.exists() and state(snap) == before, said)
check("a missing snapshot folder is refused", PC.main([str(BASE / "nope"), "--out", str(BASE / "reports" / "x.json")],
                                                     say=quiet) == 2)
existing = BASE / "reports" / "healthy.json"
old = existing.read_bytes()
check("an existing report is never overwritten", PC.main([str(snap), "--out", str(existing)], say=quiet) == 2
      and existing.read_bytes() == old)
check("no --out -> refused (bad arguments)", PC.main([str(snap)], say=quiet) == 2)

# a link inside the snapshot is reported, not followed (skipped where the OS can't make one)
lk = BASE / "linked" / "data"; shutil.copytree(snap, lk)
outside = BASE / "outside.json"; outside.write_text("{}")
try:
    os.symlink(outside, lk / "paper" / "linked.json")
    made = True
except (OSError, NotImplementedError):
    made = False
if made:
    rc, rep, _ = run(lk, "linked")
    check("a link inside the snapshot is reported and not followed",
          rc == 1 and "not a plain file" in problems(rep, "paper/linked.json") and "sha256" not in rec(rep, "paper/linked.json"))
else:
    print("SKIP a link inside the snapshot (this system can't make one here)")

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
