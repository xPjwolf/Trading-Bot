"""
dev/preserve_check.py - read-only preservation check of a SNAPSHOT COPY of the terminal's data/ folder (Phase C1).

    python dev/preserve_check.py --scratch SCRATCH SNAPSHOT_DIR --out REPORT.json

SCRATCH is the approved scratch folder: one the owner set aside by putting an empty file named PRESERVE_SCRATCH in
it. Both SNAPSHOT_DIR (a copy of data/, for example restored from the backup mirror) and the report must sit inside
it, and the report's folder must already exist (the check never creates folders). Refused (exit 2, nothing written):
  - no PRESERVE_SCRATCH file in SCRATCH, or the snapshot / report not inside SCRATCH (judged by where they really
    lead, by file-system identity), or the report inside the snapshot, or an existing report;
  - SCRATCH, the snapshot or the report's folder, or any folder above them, holding LIVE_INSTANCE, terminal.py or a
    Git checkout (.git): that is the live terminal folder (with or without its marker) or a development checkout;
  - a link, junction or redirect on the way, a network or substituted drive, or a path inside OneDrive
    (live_guard.destination_problems).
It only reads: nothing in SNAPSHOT_DIR is created, changed, moved or deleted, and key-like files (coinalyze_key.txt,
*.pem, .env ...) are counted only, never opened.

What it reports (JSON at --out, one summary line per finding on the console):
  inventory      every file: relative path, size, modified time, SHA-256, kind and family
  record counts  parquet rows (every row group decoded), JSONL lines, JSON records (paper accounts: open/closed/
                 archived trades; open shadow/decision lists)
  unreadable     parquet that won't decode, JSON that won't parse, empty files, JSONL lines that won't parse
  inconsistent   - a JSONL file whose last line is cut off (no newline / not valid JSON): an interrupted append.
                   The terminal's loaders skip that line; it is reported, never repaired.
                 - a paper account whose archive holds fewer lines than its "archived" count (trades missing), or
                   more (leftover lines the terminal trims on its next save)
                 - open shadow/decision entries also present in the finished file (the terminal keeps the finished
                   copy on load)
                 - parquet files in one folder with different column sets
                 - parquet with a time column that is unsorted, or (candles, futures: per market) has duplicate
                   times; order books repeat a time once per price level, so only their order is checked
                 - leftover .tmp / .part files
  incomplete     a folder that can't be listed, a linked folder (not followed), an empty snapshot, an account whose
                 "archived" count isn't a whole number, or a comparison that couldn't be made: each is a finding,
                 never silently skipped, so an incomplete scan can't come back clean
  manifest       SHA-256 over the sorted (path, size, sha256) list, to compare two checks of the same snapshot

What it can NOT establish: that the snapshot is complete versus the live folder (compare inventories for that),
that it was taken at one instant, or that the values are right (a hash proves the bytes didn't change, not that they
are accurate). Exit code: 0 no findings, 1 findings, 2 refused or bad arguments.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import live_guard  # noqa: E402  (link, drive and OneDrive checks on the paths)

TOOL_VERSION = 1
MARKER = "LIVE_INSTANCE"                     # same name live_guard.py uses
SCRATCH_MARKER = "PRESERVE_SCRATCH"          # the owner's "this is the approved scratch folder" file
NOT_HERE = (MARKER, "terminal.py", ".git")   # any of these on the way = live terminal folder or development checkout
SECRET = ["coinalyze_key.txt", "*_key.txt", "*.key", "*.pem", ".env", ".env.*", "secrets*", "api_keys*", "wiki.json"]
LEFTOVER = (".tmp", ".part")
TIME_COLS = ("timestamp", "ts", "t", "time")
UNIQUE_TIME = ("candles", "futures")        # order books repeat a time once per price level; candles/futures don't
CHUNK = 1 << 20


def is_secret(name):
    n = name.lower()
    return any(fnmatch.fnmatch(n, p) for p in SECRET)


def _plain_file(p):
    try:
        return os.path.isfile(p) and not os.path.islink(p) and not _is_junction(p)
    except OSError:
        return False


def _is_junction(p):
    f = getattr(os.path, "isjunction", None)
    return bool(f and f(p))


def _not_here(p):
    """Phrases for live/development folders at p or above it (read-only lookups; an error refuses)."""
    p = Path(p)
    for q in (p, *p.parents):
        for name in NOT_HERE:
            try:
                if os.path.lexists(q / name):
                    return [f"a folder on the way holds {name}: this looks like the live terminal folder or a "
                            f"development checkout - use the approved scratch folder"]
            except OSError:
                return ["a folder on the way could not be inspected"]
    return []


def refuse_reasons(snapshot, out, scratch, probe=None):
    """Reasons the check must not run (empty list = fine). Read-only lookups only; nothing is created."""
    probe = probe or live_guard.SystemProbe()
    real = lambda x: Path(os.path.normcase(os.path.realpath(x)))   # case-folded on Windows, as the OS compares
    root, snap, o = real(scratch), real(snapshot), real(out)
    if not root.is_dir():
        return ["the scratch folder doesn't exist or isn't a folder"]
    why = []
    if not _plain_file(root / SCRATCH_MARKER):
        why.append(f"the scratch folder has no {SCRATCH_MARKER} file: it isn't an approved scratch folder")
    if not snap.is_dir():
        why.append("the snapshot folder doesn't exist or isn't a folder")
    if not o.parent.is_dir():
        why.append("the report's folder doesn't exist (the check never creates folders)")
    if os.path.lexists(out) or os.path.lexists(o):
        why.append("the report file already exists (choose a new name; reports are never overwritten)")
    if o == snap or snap in o.parents:
        why.append("the report path is inside the snapshot: the snapshot must stay untouched")
    for what, path, p_real in (("the snapshot", snapshot, snap), ("the report", out, o)):
        if p_real == root or root not in p_real.parents:
            why.append(f"{what} is not inside the scratch folder")
        why += _not_here(p_real if what == "the snapshot" else p_real.parent)
        try:
            probs = live_guard.destination_problems(path, root=os.path.realpath(scratch), probe=probe)
        except Exception as e:                               # any doubt refuses
            probs = [f"its location could not be checked ({type(e).__name__})"]
        why += [f"{what}: {x}" for x in probs]
    why += _not_here(root)
    return list(dict.fromkeys(why))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                return h.hexdigest()
            h.update(b)


def family(rel):
    parts = rel.split("/")
    if len(parts) > 1:
        return parts[0]                                  # paper, orderbook, futures, weekly_review, damaged ...
    if rel.startswith("coinbase_") and rel.endswith(".parquet"):
        return "candles"
    return "top"


def _check_parquet(path, rec, unique_time=False):
    import pyarrow.parquet as pq                         # only needed here; pinned in constraints.txt
    try:
        pf = pq.ParquetFile(path)
        table = pf.read()                                # decodes every row group: catches damage past the footer
    except Exception as e:
        rec["problems"].append(f"unreadable parquet ({type(e).__name__})")
        return None
    rec["records"] = table.num_rows
    cols = table.column_names
    rec["columns"] = cols
    for c in TIME_COLS:
        if c in cols and table.num_rows:
            try:
                v = table.column(c).to_pylist()
                vv = [x for x in v if x is not None]
                if any(b < a for a, b in zip(vv, vv[1:])):
                    rec["problems"].append(f"'{c}' column not in time order")
                if unique_time:                          # candles / futures: one row per time (per market)
                    keys = list(zip(v, table.column("symbol").to_pylist())) if "symbol" in cols else v
                    keys = [k for k in keys if k is not None]
                    if len(set(keys)) != len(keys):
                        rec["problems"].append(f"'{c}' column has {len(keys) - len(set(keys))} duplicate time(s)")
            except Exception as e:                       # odd types: report, don't guess
                rec["problems"].append(f"'{c}' column couldn't be compared ({type(e).__name__})")
            break
    return cols


def _check_jsonl(path, rec):
    raw = Path(path).read_bytes()
    if not raw:
        rec["records"] = 0
        return []
    lines = raw.split(b"\n")
    tail_cut = not raw.endswith(b"\n")
    if not tail_cut:
        lines = lines[:-1]                               # the empty piece after the final newline
    good, bad = [], []
    last = len(lines) - 1
    for i, ln in enumerate(lines):
        if tail_cut and i == last:
            bad.append(i)                                # no newline: never counted, even if the fragment parses
            continue
        try:
            good.append(json.loads(ln.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            bad.append(i)
    if tail_cut or (bad and bad[-1] == last):
        rec["problems"].append("interrupted tail: the last line is cut off (an append was stopped part-way); "
                               "the terminal skips it on load")
        rec["interrupted_tail"] = True
    middle = [i for i in bad if i != last]
    if middle:
        rec["problems"].append(f"{len(middle)} unreadable line(s) before the last line (damage, not an interrupted "
                               f"append)")
    rec["records"] = len(good)
    rec["bad_lines"] = len(bad)
    return good


def _check_json(path, rec):
    try:
        d = json.loads(Path(path).read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        rec["problems"].append(f"unreadable JSON ({type(e).__name__})")
        return None
    if isinstance(d, list):
        rec["records"] = len(d)
    elif isinstance(d, dict) and isinstance(d.get("closed"), list) and isinstance(d.get("open"), list):
        rec["records"] = len(d["closed"]) + len(d["open"])
        arch = d.get("archived", 0)                      # missing = 0, as the terminal reads it
        if isinstance(arch, bool) or not isinstance(arch, int) or arch < 0:
            rec["problems"].append(f"account 'archived' count is not a whole number ({type(arch).__name__}): the "
                                   f"archive can't be compared")
            arch = None
        rec["account"] = dict(open=len(d["open"]), closed_in_file=len(d["closed"]), archived=arch)
    elif isinstance(d, dict):
        rec["records"] = len(d)
    return d


def _shadow_key(x):
    return (x.get("coin", "BTC"), x.get("setup"), x.get("side"), x.get("time"))


def _decision_key(x):
    return (x.get("bot"), x.get("trade"), x.get("t"), x.get("action"), x.get("kind"))


def check(snapshot, say=print):
    """Read-only check of `snapshot`. Returns the report dict (never writes anything)."""
    snap = Path(os.path.realpath(snapshot))
    files, secrets, loaded, schemas, scan = [], 0, {}, {}, []

    def walk_error(e):                                  # a folder that can't be listed is a finding, never skipped
        try:
            where = Path(os.fsdecode(e.filename)).relative_to(snap).as_posix()
        except (TypeError, ValueError):
            where = "?"
        scan.append(dict(path=where if where not in (".", "") else "(snapshot folder)",
                         problem=f"folder couldn't be listed ({type(e).__name__}): its files are missing from "
                                 f"this check"))

    for root, dirs, names in os.walk(snap, followlinks=False, onerror=walk_error):
        dirs.sort()
        for d in list(dirs):
            dp = Path(root) / d
            if os.path.islink(dp) or _is_junction(dp):
                dirs.remove(d)
                scan.append(dict(path=dp.relative_to(snap).as_posix(),
                                 problem="linked folder (symlink or junction): not followed, its files are missing "
                                         "from this check"))
        for n in sorted(names):
            p = Path(root) / n
            rel = p.relative_to(snap).as_posix()
            if is_secret(n):
                secrets += 1                             # never opened, never hashed, never named
                continue
            rec = dict(path=rel, family=family(rel), kind=p.suffix.lstrip(".").lower() or "none", problems=[])
            try:
                st = os.lstat(p)
            except OSError as e:
                rec["problems"].append(f"couldn't be inspected ({type(e).__name__})")
                files.append(rec)
                continue
            if os.path.islink(p) or not os.path.isfile(p):
                rec["problems"].append("not a plain file (link or special file): not followed")
                files.append(rec)
                continue
            rec.update(size=st.st_size, mtime=int(st.st_mtime))
            try:
                rec["sha256"] = sha256(p)
            except OSError as e:
                rec["problems"].append(f"couldn't be read ({type(e).__name__})")
                files.append(rec)
                continue
            if n.endswith(LEFTOVER):
                rec["problems"].append("leftover temporary file (.tmp/.part)")
            elif st.st_size == 0 and rec["kind"] in ("parquet", "json"):
                rec["problems"].append("empty file")
            elif rec["kind"] == "parquet":
                cols = _check_parquet(p, rec, unique_time=rec["family"] in UNIQUE_TIME)
                if cols is not None:
                    group = rel.rsplit("/", 1)[0] + "/" if "/" in rel else "(top-level parquet)"
                    schemas.setdefault(group, {}).setdefault(tuple(sorted(cols)), []).append(rel)
            elif rec["kind"] == "jsonl":
                loaded[rel] = _check_jsonl(p, rec)
            elif rec["kind"] == "json":
                loaded[rel] = _check_json(p, rec)
            files.append(rec)

    by_path = {f["path"]: f for f in files}
    cross = list(scan)
    if not files:
        cross.append(dict(path="(snapshot folder)", problem="the snapshot holds no files to check"
                          + (f" (only {secrets} key-like file(s), never opened)" if secrets else "")))
    # paper accounts: archive length vs the account's "archived" count
    for rel, f in by_path.items():
        acct = f.get("account")
        if not acct or not rel.endswith(".json") or acct["archived"] is None:
            continue
        arch = rel[:-5] + "_archive.jsonl"
        n_arch = by_path[arch]["records"] if arch in by_path and by_path[arch].get("records") is not None else 0
        want = acct["archived"]
        if n_arch < want:
            cross.append(dict(path=rel, problem=f"account says {want} archived trade(s) but the archive holds "
                                                f"{n_arch} readable line(s): {want - n_arch} missing"))
        elif n_arch > want:
            cross.append(dict(path=rel, problem=f"archive holds {n_arch - want} line(s) past the account's archived "
                                                f"count (leftovers of an interrupted save; the terminal trims them)"))
    # open lists vs finished files (shadows and decisions)
    for suffix, done_suffix, key in (("_shadows_open.json", "_shadows.jsonl", _shadow_key),
                                     ("_decisions_open.json", "_decisions.jsonl", _decision_key)):
        for rel, d in loaded.items():
            if not rel.endswith(suffix) or not isinstance(d, list):
                continue
            done = loaded.get(rel[: -len(suffix)] + done_suffix) or []
            try:
                done_keys = {key(x) for x in done if isinstance(x, dict)}
                dup = sum(1 for x in d if isinstance(x, dict) and key(x) in done_keys)
            except Exception as e:                       # odd entries: say so, don't pass silently
                cross.append(dict(path=rel, problem=f"open entries couldn't be compared with the finished file "
                                                    f"({type(e).__name__})"))
                continue
            if dup:
                cross.append(dict(path=rel, problem=f"{dup} open entr{'y is' if dup == 1 else 'ies are'} also in "
                                                    f"the finished file (stopped between two saves; the terminal "
                                                    f"keeps the finished copy)"))
    # one column set per parquet family
    for group, sets in schemas.items():                 # files in one folder are one kind (e.g. one feed)
        if len(sets) > 1:
            cross.append(dict(path=group, problem=f"{len(sets)} different column sets among the parquet files "
                                                  f"in this folder"))

    manifest = hashlib.sha256("".join(f"{f['path']}\t{f.get('size')}\t{f.get('sha256')}\n"
                                      for f in sorted(files, key=lambda x: x["path"])).encode()).hexdigest()
    totals = dict(files=len(files), bytes=sum(f.get("size") or 0 for f in files),
                  records=sum(f.get("records") or 0 for f in files),
                  unreadable=sum(1 for f in files if any(p.startswith(("unreadable", "couldn't", "empty"))
                                                         for p in f["problems"])),
                  interrupted_tails=sum(1 for f in files if f.get("interrupted_tail")),
                  files_with_findings=sum(1 for f in files if f["problems"]),
                  cross_file_findings=len(cross), scan_gaps=len(scan), key_like_files_skipped=secrets)
    rep = dict(tool="preserve_check", version=TOOL_VERSION, checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               manifest_sha256=manifest, totals=totals, files=files, cross_file=cross,
               not_established=["completeness versus the live folder", "a single-instant snapshot",
                                "accuracy of the values"])
    rep["ok"] = not totals["files_with_findings"] and not cross
    for f in files:
        for p in f["problems"]:
            say(f"  {f['path']}: {p}")
    for c in cross:
        say(f"  {c['path']}: {c['problem']}")
    say(f"{totals['files']} files, {totals['records']:,} records, {totals['bytes']:,} bytes; "
        f"{totals['files_with_findings']} file(s) with findings, {len(cross)} cross-file finding(s); "
        f"manifest {manifest[:16]}...")
    return rep


def main(argv=None, say=print, probe=None):
    ap = argparse.ArgumentParser(description="Read-only preservation check of a snapshot copy of data/.")
    ap.add_argument("snapshot", help="the snapshot copy of data/, inside the scratch folder (never the live folder)")
    ap.add_argument("--scratch", required=True, help=f"the approved scratch folder (holds a {SCRATCH_MARKER} file)")
    ap.add_argument("--out", required=True, help="where to write the JSON report: inside the scratch folder, "
                                                 "outside the snapshot, in a folder that already exists")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 2
    why = refuse_reasons(a.snapshot, a.out, a.scratch, probe)
    if why:
        for w in why:
            say("Refused: " + w)
        return 2
    rep = check(a.snapshot, say=say)
    why = refuse_reasons(a.snapshot, a.out, a.scratch, probe)   # again, right before the one write
    if why:
        for w in why:
            say("Refused: " + w)
        return 2
    with open(a.out, "x", encoding="utf-8") as f:           # "x": never overwrites, never follows onto a file
        json.dump(rep, f, indent=1)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
