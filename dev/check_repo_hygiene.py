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
- Only approved source and documentation files are content-scanned (CRLF, batch labels, personal paths,
  secret-shaped text), always by exact path (literal pathspecs), never by wildcard.
- It prints file names, rule names and counts only: never file contents, secret values or personal path values.
- Any Git error stops the check with a failure.
"""
import argparse, fnmatch, re, subprocess, sys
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
    ("local tool settings", [".claude/settings.local.json", ".vscode/*", ".idea/*"]),
    ("generated report", ["/chart.html", "/backtest_report.html", "/backtest_trades.csv", "tests/ui/screens/*"]),
]
WINDOWS_DUPLICATE = re.compile(r" \(\d+\)\.[^/]*$")

# Allow-list of what may be tracked. A new kind of file needs a reviewed PR that adds it here.
TOP_FILES = {".gitignore", ".gitattributes", "requirements.txt", "constraints.txt"}
TOP_EXT = {".py", ".md", ".cmd"}
DIR_EXT = {".github/workflows/": {".yml"}, "dev/": {".py", ".ps1", ".txt"},
           "docs/": {".md"}, "tests/": {".py", ".md"}}

# Personal absolute paths: a Windows, Linux or Mac user folder. Placeholder user names are fine.
PATH_GREP = r"[A-Za-z]:[\\/]+Users[\\/]+[A-Za-z0-9._-]+|/(home|Users)/[A-Za-z0-9._-]+"
PATH_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([A-Za-z0-9._-]+)|/(?:home|Users)/([A-Za-z0-9._-]+)")
PLACEHOLDER_USERS = {"name", "someone", "user", "username", "you", "example", "public", "default"}
# The only approved real paths: the LIVE-folder guards in the dev tools (kept until the LIVE_INSTANCE guard replaces
# them). Each is pinned to its file AND the exact shape of its one line; the user name itself is not written here.
_USER = r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\Downloads\\cmd"
FUNCTIONAL_PATH_GUARDS = {
    "dev/check_env.py": re.compile(r'LIVE_DIR = Path\(r"' + _USER + r'"\)'),
    "dev/run_tests.ps1": re.compile(r"\$LiveDir = '" + _USER + "'"),
    "dev/setup_venv.ps1": re.compile(r"\$LiveDir = '" + _USER + "'"),
}

SECRET_PATTERNS = {
    "private key block": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "GitHub token": r"gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,}",
    "API secret key": r"(^|[^A-Za-z0-9])sk-(ant-)?[A-Za-z0-9_-]{32,}",
    "AWS access key": r"AKIA[0-9A-Z]{16}",
    "Slack token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
}
CMD_LABELS = ["^[[:space:]]*:[A-Za-z]", "goto", "call[[:space:]]+:"]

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
]
MUST_NOT_IGNORE = [
    "terminal.py", "README.md", "PHONE.md", "CLAUDE.md", "requirements.txt", "constraints.txt",
    "schedule_openindex_checkup.cmd", "openindex_checkup.py", "sync_openindex.py", "backup_data.py",
    "data_check.py", "trade_memory.py", "tests/test_backup.py", "tests/test_new_feature.py", "tests/ui/ui_new.py",
    "tests/ui/README.md", "docs/DEPLOY.md", "docs/ARCHITECTURE.md", "docs/NEW_GUIDE.md", "docs/OPENINDEX_GUIDE.md",
    "docs/ONBOARDING_NOTES.md", "docs/patching.md", "dev/new_tool.py", "dev/check_repo_hygiene.py",
    "dev/inventory-windows-py313.txt", ".github/workflows/tests.yml", ".gitattributes",
]


def git(repo, *args, data=None, ok=(0,), literal=False):
    # literal=True: paths after "--" are exact names, never wildcards (git grep; check-ignore refuses this option)
    cmd = ["git", *(["--literal-pathspecs"] if literal else []), "-c", "core.quotepath=off", "-c", "color.ui=never",
           "-C", str(repo), *args]
    r = subprocess.run(cmd, input=data, capture_output=True)
    if r.returncode not in ok:
        raise SystemExit(f"repo hygiene: git {args[0]} failed (exit {r.returncode}); check stopped")
    return r.stdout.decode("utf-8", "replace")


def zsplit(text):
    return [x for x in text.split("\0") if x]


def matches(path, pattern):
    path, pattern = path.lower(), pattern.lower()
    if pattern.startswith("/"):
        return "/" not in path and fnmatch.fnmatchcase(path, pattern[1:])
    target = path if "/" in pattern else path.rsplit("/", 1)[-1]
    return fnmatch.fnmatchcase(target, pattern)


def name_rule(path):
    """The first name rule a path breaks, or None. Uses the name only, never the contents."""
    for rule, patterns in PROHIBITED:
        if any(matches(path, p) for p in patterns):
            return rule
    if WINDOWS_DUPLICATE.search(path):
        return "Windows duplicate download"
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


def grep(repo, rev, paths, *args):
    """git grep over exact approved paths only. Returns (path, rest) pairs; never prints anything."""
    found = []
    for i in range(0, len(paths), 100):              # never call with an empty path list (that means "everything")
        chunk = paths[i:i + 100]
        where = ["--cached"] if rev is None else []
        tail = [] if rev is None else [rev]
        out = git(repo, "grep", *where, "-I", *args, *tail, "--", *chunk, ok=(0, 1), literal=True)
        for line in out.splitlines():
            if rev is not None:
                line = line[len(rev) + 1:]          # "rev:path..."
            path, _, rest = line.partition(":")
            found.append((path, rest))
    return found


def check_source(repo, rev=None):
    """All checks on one source: the index (rev=None) or one commit. Returns [(rule, path, detail)]."""
    problems = []
    add = lambda rule, path, detail="": problems.append((rule, path, detail))
    approved = {}                                    # path -> sha: the only files whose contents may be read

    for mode, sha, path, bad in entries(repo, rev):  # 1. names and entry types first
        rule = bad or (None if mode in REGULAR_MODES else f"unsupported Git entry (mode {mode}: symlink/submodule?)")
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

    src = ["--cached"] if rev is None else [f"--source={rev}"]                 # 3. explicit text + LF rule
    vals = zsplit(git(repo, "check-attr", "-z", *src, "text", "eol", "--", *paths))
    attrs = {}
    for i in range(0, len(vals) - 2, 3):
        attrs.setdefault(vals[i], {})[vals[i + 1]] = vals[i + 2]
    for p in paths:
        a = attrs.get(p, {})
        if a.get("text") != "set" or a.get("eol") != "lf":
            add("not marked as text with LF in .gitattributes", p)

    for p in sorted({p for p, _ in grep(repo, rev, paths, "-l", "-F", "-e", "\r")}):  # 4. contents (approved only)
        add("stored with CRLF line endings", p)

    cmds = [p for p in paths if p.lower().endswith((".cmd", ".bat"))]
    label_args = [x for pat in CMD_LABELS for x in ("-e", pat)]
    for p in sorted({p for p, _ in grep(repo, rev, cmds, "-l", "-i", "-E", *label_args)} if cmds else ()):
        add("batch-file label or goto (unsafe with LF endings)", p)

    real, guards = {}, {}
    for p, rest in grep(repo, rev, paths, "-n", "-E", "-e", PATH_GREP):
        text = rest.partition(":")[2]
        users = [u for m in PATH_RE.finditer(text) for u in m.groups() if u]
        if all(u.lower() in PLACEHOLDER_USERS for u in users):
            continue
        rule = FUNCTIONAL_PATH_GUARDS.get(p)
        if rule and rule.fullmatch(text.strip()):
            guards[p] = guards.get(p, 0) + 1
        else:
            real[p] = real.get(p, 0) + 1
    for p, n in sorted(real.items()):
        add("personal absolute path", p, f"{n} line(s)")
    for p, n in sorted(guards.items()):
        if n > 1:
            add("approved LIVE-folder guard appears more than once", p, f"{n} lines")

    for name, pattern in SECRET_PATTERNS.items():
        for p in sorted({p for p, _ in grep(repo, rev, paths, "-l", "-E", "-e", pattern)}):
            add(f"secret-shaped text ({name})", p)
    return problems


def check_gitignore(repo):
    """Tracked files the .gitignore matches, and the synthetic must / must-not ignore lists (names only)."""
    problems = []
    for f in zsplit(git(repo, "ls-files", "-ci", "--exclude-standard", "-z")):
        problems.append(("tracked but matched by .gitignore", f, ""))
    names = MUST_IGNORE + MUST_NOT_IGNORE
    found = set(zsplit(git(repo, "check-ignore", "--no-index", "--stdin", "-z",
                           data=("\0".join(names) + "\0").encode(), ok=(0, 1))))
    problems += [(".gitignore no longer ignores a forbidden name", n, "synthetic") for n in MUST_IGNORE
                 if n not in found]
    problems += [(".gitignore would hide a legitimate file", n, "synthetic") for n in MUST_NOT_IGNORE if n in found]
    return problems


def check(repo):
    """The default check: the index plus the .gitignore rules."""
    return check_source(repo) + check_gitignore(repo)


def check_commits(repo, rev_range):
    """Every commit in the range, one by one, so a file added and removed again can't slip through."""
    revs = git(repo, "rev-list", "--reverse", rev_range).split()
    if not revs:
        raise SystemExit(f"repo hygiene: no commits in {rev_range}; nothing to verify (check stopped)")
    return [(rule, f"{rev[:12]}:{path}", detail) for rev in revs for rule, path, detail in check_source(repo, rev)], revs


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
