"""
dev/preserve_check.py - read-only preservation check of a SNAPSHOT COPY of the terminal's data/ folder (Phase C1).

    python dev/preserve_check.py SNAPSHOT_DIR --out REPORT.json

SNAPSHOT_DIR is a copy of data/ (for example restored from the backup mirror into a scratch folder). It is never
the live folder: the check refuses a folder that holds, or sits inside a folder that holds, a LIVE_INSTANCE marker,
and a report path inside the snapshot. It only reads: files are opened read-only, nothing in SNAPSHOT_DIR is
created, changed, moved or deleted, and key-like files (coinalyze_key.txt, *.pem, .env ...) are listed by count only,
never opened.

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

TOOL_VERSION = 1
MARKER = "LIVE_INSTANCE"                     # same name live_guard.py uses
SECRET = ["coinalyze_key.txt", "*_key.txt", "*.key", "*.pem", ".env", ".env.*", "secrets*", "api_keys*", "wiki.json"]
LEFTOVER = (".tmp", ".part")
TIME_COLS = ("timestamp", "ts", "t", "time")
UNIQUE_TIME = ("candles", "futures")        # order books repeat a time once per price level; candles/futures don't
CHUNK = 1 << 20


def is_secret(name):
    n = name.lower()
    return any(fnmatch.fnmatch(n, p) for p in SECRET)


def refuse_reasons(snapshot, out=None):
    """Reasons the check must not run (empty list = fine). Read-only lookups only."""
    why = []
    snap = Path(os.path.realpath(snapshot))
    if not snap.is_dir():
        return ["the snapshot folder doesn't exist or isn't a folder"]
    for p in (snap, *snap.parents):
        try:
            if os.path.lexists(p / MARKER):
                why.append("a LIVE_INSTANCE marker is in the snapshot folder or above it: this looks like the live "
                           "terminal folder - check a copy instead")
                break
        except OSError:
            why.append("a folder above the snapshot could not be inspected")
            break
    if out is not None:
        o = Path(os.path.realpath(out))
        if o == snap or snap in o.parents:
            why.append("the report path is inside the snapshot: the snapshot must stay untouched")
    return why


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
        rec["account"] = dict(open=len(d["open"]), closed_in_file=len(d["closed"]), archived=d.get("archived", 0))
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
    files, secrets, loaded, schemas = [], 0, {}, {}
    for root, dirs, names in os.walk(snap, followlinks=False):
        dirs.sort()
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
    cross = []
    # paper accounts: archive length vs the account's "archived" count
    for rel, f in by_path.items():
        acct = f.get("account")
        if not acct or not rel.endswith(".json"):
            continue
        arch = rel[:-5] + "_archive.jsonl"
        n_arch = by_path[arch]["records"] if arch in by_path and by_path[arch].get("records") is not None else 0
        want = acct["archived"] or 0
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
            except Exception:
                dup = 0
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
                  cross_file_findings=len(cross), key_like_files_skipped=secrets)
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


def main(argv=None, say=print):
    ap = argparse.ArgumentParser(description="Read-only preservation check of a snapshot copy of data/.")
    ap.add_argument("snapshot", help="the snapshot copy of data/ (never the live folder)")
    ap.add_argument("--out", required=True, help="where to write the JSON report (outside the snapshot)")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 2
    why = refuse_reasons(a.snapshot, a.out)
    if why:
        for w in why:
            say("Refused: " + w)
        return 2
    rep = check(a.snapshot, say=say)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        say("Refused: the report file already exists (choose a new name; reports are never overwritten)")
        return 2
    with open(out, "x", encoding="utf-8") as f:
        json.dump(rep, f, indent=1)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
