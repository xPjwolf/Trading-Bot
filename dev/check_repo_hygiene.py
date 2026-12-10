"""Repository hygiene check: keeps things that must never be public out of this public repo.

    python dev/check_repo_hygiene.py                          # staged files (the index) + the .gitignore rules
    python dev/check_repo_hygiene.py --commits origin/main..HEAD   # every outgoing commit, one by one
    python dev/check_repo_hygiene.py --repo DIR ...           # another Git folder (used by the tests)

It is the mandatory check before anything is published (CLAUDE.md, "Before publishing") and also runs in
GitHub Actions on Linux and Windows. GitHub CI is a second safeguard, not the main confidentiality boundary.

How it stays safe (fails closed):
- It reads only what Git has stored (the index or a commit), never untracked files, so it cannot open a key file
  or data/ that merely sits in the folder.
- Names come first. A file whose name or type is prohibited, not on the allow-list, has unusual characters, or is
  not a plain file (symlink, submodule, conflict entry...) is reported and its contents are NEVER read.
- Only approved source and documentation blobs are read, by object id, after the name and entry checks. Each must
  be plain UTF-8 text (no NUL bytes, control characters, byte-order mark or other encodings) whatever
  .gitattributes says; anything else is reported as binary/unsupported content. Content checks (CRLF, batch labels,
  personal paths, secret-shaped text) run here in Python on that verified text, never through git grep -I, which
  silently skips files that look binary.
- Names that Windows can't check out also fail: reserved device names (CON, NUL, COM1...) in any folder or file
  name, with or without an extension, components ending in a dot, and names that differ only by letter case.
- The .gitignore rules are judged from the exact .gitignore being published (staged or committed), in a throwaway
  Git folder with no personal or global Git settings, never from the working copy. The policy files (.gitignore,
  .gitattributes, this checker) in the working folder must be byte-identical to the ones being published, or the
  check fails: what is checked is what is published.
- Each approved LIVE-folder guard line must appear exactly once in its file: missing, replaced, duplicated or
  modified guard lines fail.
- It prints file names, rule names and counts only: never file contents, secret values or personal path values.
- Any Git error stops the check with a failure.

Known limitations (backlog, not checked yet): hidden Unicode such as bidirectional overrides or zero-width
characters; commit messages, author/committer names and emails (review them by hand, CLAUDE.md "Before
publishing"); personal identifiers other than home-folder paths (email addresses, other drives, UNC paths); secrets
other than the five token shapes below (generic high-entropy strings, unknown key formats).
"""
import argparse, fnmatch, hashlib, os, re, shutil, stat, subprocess, sys, tempfile
from pathlib import Path, PurePosixPath

MAX_BYTES = 1_000_000
REGULAR_MODES = {"100644", "100755"}
SAFE_NAME = re.compile(r"[A-Za-z0-9._/-]+")

# Never tracked. Matching ignores case (Windows treats names that way, Linux Git does not).
#   "name*"   no "/": matched against the file name, in any folder
#   "a/b*"    with "/": matched against the whole path ("*" also crosses folders)
#   "/name*"  leading "/": a file in the top folder only (same as the anchored .gitignore rules)
PROHIBITED = [
    ("key or credential", ["coinalyze_key.txt", "*_key.txt", "*.key", "*.pem", "*.p12", "*.pfx", ".env", ".env.*",
                           "secrets*", "api_keys*", "id_rsa*", "id_ed25519*", "credentials*.json", "wiki.json",
                           ".netrc", ".pypirc", ".openindex/*", "*/.openindex/*"]),
    ("data, learning memory or database", ["data/*", "*/data/*", "backups/*", "*/backups/*", "*.parquet",
                                           "*.feather", "*.pkl", "*.pickle", "*.joblib", "*.jsonl", "*.db",
                                           "*.sqlite", "*.sqlite3"]),
    ("log file", ["*.log"]),
    ("archive or backup", ["*.zip", "*.7z", "*.rar", "*.tar", "*.gz", "*.tgz", "*.bak", "*.orig", "*.rej", "*.tmp",
                           "*.swp", "*~", "~$*"]),
    ("bundle, patch or AI handoff note", ["*bundle*.txt", "*.patch", "*.diff", "/*_onboarding.md",
                                          "/openindex_*.md", "/ai-collaboration-*.md"]),
    ("live-only marker", ["/live_instance", "/deployed_version"]),
    ("local tool settings", [".claude/settings.local.json", "*/.claude/settings.local.json", ".vscode/*",
                             "*/.vscode/*", ".idea/*", "*/.idea/*"]),
    ("local environment, cache or system file", ["__pycache__/*", "*/__pycache__/*", "*.pyc", ".venv/*", "*/.venv/*",
                                                 "venv/*", "*/venv/*", ".tmp/*", "*/.tmp/*", ".pytest_cache/*",
                                                 "*/.pytest_cache/*", ".ipynb_checkpoints/*", "*/.ipynb_checkpoints/*",
                                                 "*.egg-info/*", "tests/ui/.cache/*", "thumbs.db", "desktop.ini",
                                                 ".ds_store"]),
    ("generated report", ["/chart.html", "/backtest_report.html", "/backtest_trades.csv", "tests/ui/screens/*"]),
]
WINDOWS_DUPLICATE = re.compile(r" \(\d+\)\.[^/]*$")
WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {f"{d}{i}" for d in ("com", "lpt") for i in range(10)}
POLICY_FILES = (".gitignore", ".gitattributes", "dev/check_repo_hygiene.py")

# Allow-list of what may be tracked. A new kind of file needs a reviewed PR that adds it here.
TOP_FILES = {".gitignore", ".gitattributes", "requirements.txt", "constraints.txt"}
TOP_EXT = {".py", ".md", ".cmd"}
DIR_EXT = {".github/workflows/": {".yml"}, "dev/": {".py", ".ps1", ".txt"},
           "docs/": {".md"}, "tests/": {".py", ".md"}}

# Personal absolute paths: a Windows, Linux or Mac user folder. Placeholder user names are fine.
PATH_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([A-Za-z0-9._-]+)|/(?:home|Users)/([A-Za-z0-9._-]+)")
PLACEHOLDER_USERS = {"name", "someone", "user", "username", "you", "example", "public", "default"}
# The only approved real paths: the three LIVE-folder guard lines in the dev tools, kept unchanged until the
# LIVE_INSTANCE guard replaces them. Each is pinned to its file and the SHA-256 of its exact line (UTF-8, without the
# line break), so a different user name, drive letter, folder or even spacing fails. The path itself is not written
# here and is never printed. Changing a guard line means a reviewed PR that updates its fingerprint.
FUNCTIONAL_PATH_GUARDS = {
    "dev/check_env.py": "dc67b4ebc28c4fcfba5857c5a0638fb16b6bee3f99bab7c8a62bb53574db01c5",
    "dev/run_tests.ps1": "da93699f55cd8972f8a3221aba3c9292fe170dae89d91db1e8417ee08ac10c28",
    "dev/setup_venv.ps1": "da93699f55cd8972f8a3221aba3c9292fe170dae89d91db1e8417ee08ac10c28",
}

SECRET_PATTERNS = {name: re.compile(pattern, re.M) for name, pattern in {
    "private key block": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "GitHub token": r"gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,}",
    "API secret key": r"(^|[^A-Za-z0-9])sk-(ant-)?[A-Za-z0-9_-]{32,}",
    "AWS access key": r"AKIA[0-9A-Z]{16}",
    "Slack token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
}.items()}
CMD_LABELS = re.compile(r"^[ \t]*:[A-Za-z]|goto|call\s+:", re.I | re.M)
ALLOWED_CONTROLS = {"\t", "\n", "\r"}            # CR is allowed here only so it can be reported as CRLF below

# Synthetic names (never real files) that .gitignore must keep ignoring / must never hide.
MUST_IGNORE = [
    "coinalyze_key.txt", "notes_key.txt", "server.pem", "cert.p12", "id_ed25519", ".env", "wiki.json",
    ".openindex/wiki.json", ".claude/settings.local.json", "data/paper/project.json", "backups/data/x.parquet",
    "tests/data/x.json", "trading-bot-bundle.txt", "CODEX_ONBOARDING.md", "OPENINDEX_NOTES.md",
    "AI-Collaboration-003-Phase1-Assessment.md", "fix.patch", "docs/fix.diff", "LIVE_INSTANCE", "DEPLOYED_VERSION",
    "openindex_checkup.log", "cache.db", "x.sqlite3", "candles.parquet", "model.pkl", "terminal.py.bak", "x.tmp",
    "notes.zip", "notes.7z", "notes.tar", "notes.tgz", "notes.rar", "chart.html", "backtest_report.html",
    "backtest_trades.csv", "terminal (2).py", "terminal (12).py", "tests/ui/screens/a.png", "tests/ui/.cache/x.js",
    "__pycache__/x.pyc", ".venv/x.py", ".tmp/x.txt", ".vscode/settings.json",
    "tests/.vscode/x.py", "docs/.idea/x.md", "dev/.claude/settings.local.json", "tests/__pycache__/x.py",
    "dev/.venv/x.py", "tests/venv/x.py", "docs/.tmp/x.md", "tests/.pytest_cache/x.py", "tests/.ipynb_checkpoints/x.py",
    "dev/x.egg-info/PKG-INFO",
]
MUST_NOT_IGNORE = [
    "terminal.py", "README.md", "PHONE.md", "CLAUDE.md", "requirements.txt", "constraints.txt",
    "schedule_openindex_checkup.cmd", "openindex_checkup.py", "sync_openindex.py", "backup_data.py",
    "data_check.py", "trade_memory.py", "tests/test_backup.py", "tests/test_new_feature.py", "tests/ui/ui_new.py",
    "tests/ui/README.md", "docs/DEPLOY.md", "docs/ARCHITECTURE.md", "docs/NEW_GUIDE.md", "docs/OPENINDEX_GUIDE.md",
    "docs/ONBOARDING_NOTES.md", "docs/patching.md", "dev/new_tool.py", "dev/check_repo_hygiene.py",
    "dev/inventory-windows-py313.txt", ".github/workflows/tests.yml", ".gitattributes",
    "docs/vscode-setup.md", "docs/idea-notes.md", "dev/claude_settings_notes.md", "tests/test_venv_guard.py",
    "docs/cache.md",
]


def git(repo, *args, data=None, ok=(0,), raw=False, env=None):
    cmd = ["git", "-c", "core.quotepath=off", "-c", "color.ui=never", "-C", str(repo), *args]
    r = subprocess.run(cmd, input=data, capture_output=True, env=env)
    if r.returncode not in ok:
        raise SystemExit(f"repo hygiene: git {args[0]} failed (exit {r.returncode}); check stopped")
    return r.stdout if raw else r.stdout.decode("utf-8", "replace")


def zsplit(text):
    return [x for x in text.split("\0") if x]


def matches(path, pattern):
    path, pattern = path.lower(), pattern.lower()
    if pattern.startswith("/"):
        return "/" not in path and fnmatch.fnmatchcase(path, pattern[1:])
    target = path if "/" in pattern else path.rsplit("/", 1)[-1]
    return fnmatch.fnmatchcase(target, pattern)


def windows_unsafe(path):
    """Why Windows can't check this path out (reserved device name or trailing dot in any component), or None."""
    for part in path.split("/"):
        if part.endswith("."):
            return "path component ends with a dot (Windows can't check it out)"
        if part.split(".")[0].lower() in WINDOWS_RESERVED:
            return "Windows-reserved device name (Windows can't check it out)"
    return None


def name_rule(path):
    """The first name rule a path breaks, or None. Uses the name only, never the contents."""
    for rule, patterns in PROHIBITED:
        if any(matches(path, p) for p in patterns):
            return rule
    if WINDOWS_DUPLICATE.search(path):
        return "Windows duplicate download"
    bad = windows_unsafe(path)
    if bad:
        return bad
    if not SAFE_NAME.fullmatch(path) or path.startswith("/") or "//" in path:
        return "unusual characters in file name"
    ext = PurePosixPath(path).suffix.lower()
    if "/" not in path:
        ok = path in TOP_FILES or ext in TOP_EXT
    else:
        ok = any(path.startswith(d) and ext in exts for d, exts in DIR_EXT.items())
    return None if ok else "file type or folder not on the allow-list"


def entries(repo, rev):
    """(mode, sha, path, problem) for every stored entry of the index (rev=None) or of a commit."""
    out = []
    if rev is None:
        for line in zsplit(git(repo, "ls-files", "-s", "-z")):
            meta, path = line.split("\t", 1)
            mode, sha, stage = meta.split()
            bad = None if stage == "0" else "unmerged (conflict) entry"
            out.append((mode, sha, path, bad))
    else:
        for line in zsplit(git(repo, "ls-tree", "-r", "-z", "--full-tree", rev)):
            meta, path = line.split("\t", 1)
            mode, kind, sha = meta.split()
            out.append((mode, sha, path, None if kind == "blob" else f"unsupported Git entry ({kind})"))
    return out


def read_blobs(repo, shas):
    """Raw bytes of the given blobs, by object id. Called only with approved, size-checked files."""
    wanted = sorted(set(shas))
    if not wanted:
        return {}
    out = git(repo, "cat-file", "--batch", data=("\n".join(wanted) + "\n").encode(), raw=True)
    blobs, pos = {}, 0
    for _ in wanted:
        nl = out.index(b"\n", pos)
        head = out[pos:nl].split()
        if len(head) != 3 or head[1] != b"blob":
            raise SystemExit("repo hygiene: unexpected object while reading an approved file; check stopped")
        size = int(head[2])
        blobs[head[0].decode()] = out[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return blobs


def blob_sizes(repo, shas):
    """Object sizes by id (metadata only, contents are not loaded). A missing object stops the check."""
    wanted = sorted(set(shas))
    if not wanted:
        return {}
    out = git(repo, "cat-file", "--batch-check=%(objectname) %(objectsize)", data=("\n".join(wanted) + "\n").encode())
    sizes = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].isdigit():
            raise SystemExit("repo hygiene: missing or unexpected object while checking sizes; check stopped")
        sizes[parts[0]] = int(parts[1])
    if set(sizes) != set(wanted):
        raise SystemExit("repo hygiene: missing object while checking sizes; check stopped")
    return sizes


def policy_blobs(repo, ents):
    """The policy files being published: ({path: sha} small enough to read, {path: size} over MAX_BYTES).
    The size gate runs before any read, so an oversized policy file's contents are never loaded."""
    regular = regular_blobs(ents)
    present = {f: regular[f] for f in POLICY_FILES if f in regular}
    sizes = blob_sizes(repo, present.values())
    big = {f: sizes[sha] for f, sha in present.items() if sizes[sha] > MAX_BYTES}
    return {f: sha for f, sha in present.items() if f not in big}, big


def as_text(data):
    """(text, None) for plain UTF-8 text, or (None, reason) for binary or unsupported encoded content."""
    if data.startswith(b"\xef\xbb\xbf"):
        return None, "byte-order mark"
    if b"\0" in data:
        return None, "NUL byte"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not valid UTF-8"
    if any((c < " " and c not in ALLOWED_CONTROLS) or "\x7f" <= c <= "\x9f" for c in text):
        return None, "control characters"
    return text, None


def case_collisions(paths):
    """Paths that collide with another file or folder name when letter case is ignored (as on Windows)."""
    seen = {}
    for p in paths:
        parts = p.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            seen.setdefault(prefix.lower(), set()).add(prefix)
    clash = {name for group in seen.values() if len(group) > 1 for name in group}
    return {p for p in paths if any("/".join(p.split("/")[:i]) in clash for i in range(1, p.count("/") + 2))}


def regular_blobs(ents):
    return {path: sha for mode, sha, path, bad in ents if not bad and mode in REGULAR_MODES}


def check_source(repo, rev=None, ents=None):
    """All checks on one source: the index (rev=None) or one commit. Returns [(rule, path, detail)]."""
    problems = []
    add = lambda rule, path, detail="": problems.append((rule, path, detail))
    approved = {}                                    # path -> sha: the only files whose contents may be read
    ents = entries(repo, rev) if ents is None else ents
    collide = case_collisions([path for _, _, path, _ in ents])

    for mode, sha, path, bad in ents:                # 1. names and entry types first
        rule = bad or (None if mode in REGULAR_MODES else f"unsupported Git entry (mode {mode}: symlink/submodule?)")
        rule = rule or ("names differ only by letter case (collide on Windows)" if path in collide else None)
        rule = rule or name_rule(path)
        if rule:
            add(rule, path)                          # contents of this file are never read
        else:
            approved[path] = sha
    paths = sorted(approved)
    if not paths:
        return problems

    out = git(repo, "cat-file", "--batch-check=%(objectname) %(objectsize)",   # 2. sizes (metadata only)
              data=("\n".join(approved[p] for p in paths) + "\n").encode())
    size = dict(l.split() for l in out.splitlines() if l.strip())
    for p in paths:
        if int(size.get(approved[p], 0)) > MAX_BYTES:
            add("file over 1 MB", p, f"{size[approved[p]]} bytes")

    # 3. explicit text + LF rule. git check-attr loads every .gitattributes blob of this snapshot itself, so it is
    #    skipped (and the check fails) when any of them is over the size limit.
    attr_files = {path: sha for mode, sha, path, _ in ents
                  if mode != "160000" and PurePosixPath(path).name.lower() == ".gitattributes"}
    attr_sizes = blob_sizes(repo, attr_files.values())
    big_attr = {path: attr_sizes[sha] for path, sha in attr_files.items() if attr_sizes[sha] > MAX_BYTES}
    for path, n in sorted(big_attr.items()):
        add("attribute rules skipped: .gitattributes over 1 MB", path, f"{n} bytes")
    if not big_attr:
        src = ["--cached"] if rev is None else [f"--source={rev}"]
        vals = zsplit(git(repo, "check-attr", "-z", *src, "text", "eol", "--", *paths))
        attrs = {}
        for i in range(0, len(vals) - 2, 3):
            attrs.setdefault(vals[i], {})[vals[i + 1]] = vals[i + 2]
        for p in paths:
            a = attrs.get(p, {})
            if a.get("text") != "set" or a.get("eol") != "lf":
                add("not marked as text with LF in .gitattributes", p)

    readable = [p for p in paths if int(size.get(approved[p], 0)) <= MAX_BYTES]   # 4. contents (approved only)
    blobs = read_blobs(repo, [approved[p] for p in readable])
    guards = {}
    for p in readable:
        text, why = as_text(blobs[approved[p]])
        if why:
            add("binary or unsupported encoded content in a text file", p, why)
            continue
        if "\r" in text:
            add("stored with CRLF line endings", p)
        if p.lower().endswith((".cmd", ".bat")) and CMD_LABELS.search(text):
            add("batch-file label or goto (unsafe with LF endings)", p)
        real, fingerprint = 0, FUNCTIONAL_PATH_GUARDS.get(p)
        for line in text.split("\n"):
            if fingerprint and hashlib.sha256(line.encode("utf-8")).hexdigest() == fingerprint:
                guards[p] = guards.get(p, 0) + 1     # the approved guard line itself
                continue
            users = [u for m in PATH_RE.finditer(line) for u in m.groups() if u]
            if any(u.lower() not in PLACEHOLDER_USERS for u in users):
                real += 1
        if real:
            add("personal absolute path", p, f"{real} line(s)")
        for name, pattern in SECRET_PATTERNS.items():
            if pattern.search(text):
                add(f"secret-shaped text ({name})", p)
    for p in sorted(FUNCTIONAL_PATH_GUARDS):         # 5. each approved guard line exactly once in its own file
        n = guards.get(p, 0)
        if n == 0:
            add("approved LIVE-folder guard line missing, replaced or modified", p)
        elif n > 1:
            add("approved LIVE-folder guard appears more than once", p, f"{n} lines")
    return problems


def _rmtree(path):
    shutil.rmtree(path, onexc=lambda f, p, e: (os.chmod(p, stat.S_IWRITE), f(p)))


def check_gitignore(repo, ents, matrix=True):
    """Judge the .gitignore being published (from the index or commit, never the working copy) in a throwaway Git
    folder with no system, global or personal Git settings: tracked files it would ignore, and (matrix=True) the
    synthetic must / must-not ignore lists. Names only."""
    small, big = policy_blobs(repo, ents)
    if ".gitignore" in big:                          # fail closed without loading it
        return [("policy file over 1 MB: .gitignore not evaluated", ".gitignore", f"{big['.gitignore']} bytes")]
    ignore = read_blobs(repo, [small[".gitignore"]])[small[".gitignore"]] if ".gitignore" in small else b""
    tracked = sorted({path for _, _, path, _ in ents if not windows_unsafe(path)})   # those already fail by name
    tmp = tempfile.mkdtemp(prefix="hygiene-ignore-")
    try:
        Path(tmp, "gitconfig").write_bytes(b"")
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(Path(tmp, "gitconfig")),
               "HOME": tmp, "XDG_CONFIG_HOME": tmp, "USERPROFILE": tmp}
        work = Path(tmp, "repo")
        git(tmp, "init", "-q", "--template=", str(work), env=env)
        (work / ".gitignore").write_bytes(ignore)
        names = tracked + (MUST_IGNORE + MUST_NOT_IGNORE if matrix else [])
        found = set(zsplit(git(work, "check-ignore", "--no-index", "--stdin", "-z",
                               data=("\0".join(names) + "\0").encode(), ok=(0, 1), env=env)))
    finally:
        _rmtree(tmp)
    problems = [("tracked but matched by .gitignore", f, "") for f in tracked if f in found]
    if matrix:
        problems += [(".gitignore no longer ignores a forbidden name", n, "synthetic") for n in MUST_IGNORE
                     if n not in found]
        problems += [(".gitignore would hide a legitimate file", n, "synthetic") for n in MUST_NOT_IGNORE
                     if n in found]
    return problems


def check_policy(repo, ents, what):
    """The policy files in the working folder must be byte-identical to the ones being published (fail closed)."""
    small, big = policy_blobs(repo, ents)
    blobs = read_blobs(repo, list(small.values()))   # size-checked policy files only
    problems = []
    for f in POLICY_FILES:
        if f in big:                                 # fail closed without loading it
            problems.append(("policy file over 1 MB: not compared", f, f"{big[f]} bytes"))
            continue
        stored = blobs[small[f]] if f in small else None
        local = Path(repo, f)
        work = local.read_bytes() if local.is_file() and not local.is_symlink() else None
        if stored != work:
            problems.append((f"policy file in the working folder differs from the {what}", f, ""))
    return problems


def check(repo):
    """The default check: the staged files (index), their .gitignore, and the policy files."""
    ents = entries(repo, None)
    return check_source(repo, None, ents) + check_gitignore(repo, ents) + check_policy(repo, ents, "staged files")


def check_commits(repo, rev_range):
    """Every commit in the range, one by one (so a file added and removed again can't slip through), each with its
    own committed .gitignore for tracked-but-ignored files. The must / must-not ignore lists judge the last commit's
    .gitignore (the policy being published), and the policy files must match that last commit."""
    revs = git(repo, "rev-list", "--reverse", rev_range).split()
    if not revs:
        raise SystemExit(f"repo hygiene: no commits in {rev_range}; nothing to verify (check stopped)")
    problems = []
    for rev in revs:
        ents = entries(repo, rev)
        problems += [(rule, f"{rev[:12]}:{path}", detail)
                     for rule, path, detail in check_source(repo, rev, ents)
                     + check_gitignore(repo, ents, matrix=(rev == revs[-1]))]
    problems += check_policy(repo, entries(repo, revs[-1]), "last commit being published")
    return problems, revs


def main(argv=None):
    ap = argparse.ArgumentParser(description="Repository hygiene check")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--commits", metavar="RANGE", help="check every commit in RANGE, e.g. origin/main..HEAD")
    args = ap.parse_args(argv)
    if args.commits:
        problems, revs = check_commits(args.repo, args.commits)
        what = f"{len(revs)} commit(s) in {args.commits}"
    else:
        problems = check(args.repo)
        what = f"{len(zsplit(git(args.repo, 'ls-files', '-z')))} staged files"
    for rule, path, detail in problems:
        print(f"FAIL  {rule}: {path}" + (f"  ({detail})" if detail else ""))
    print(f"repo hygiene: {'ALL OK' if not problems else str(len(problems)) + ' problem(s)'} ({what})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
