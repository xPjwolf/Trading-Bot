"""CI test for dev/check_repo_hygiene.py (runs in GitHub Actions only, like the other tests for now).

Builds throwaway Git folders with synthetic files only: placeholder text, made-up names, a made-up user name and a
fake token assembled at run time. No real data, keys or personal paths. Proves each rule fires when it should,
stays quiet for legitimate files, never reads prohibited files, checks every commit, and never prints values.
Uses the repo's real .gitignore and .gitattributes, so it also guards those rules."""
import hashlib, os, shutil, stat, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import check_repo_hygiene as h

results, temp_dirs = [], []
FAKE_USER = "alice" + "example" + "zz"                                   # made up
LEAK = "C:" + "\\Users\\" + FAKE_USER + "\\notes"
GUARD_PATH = "C:" + "\\Users\\" + FAKE_USER + "\\Downloads\\cmd"
FAKE_TOKEN = "gh" + "p_" + "Q" * 36                                      # shaped like a token, not one


def check(name, ok, info=""):
    results.append(bool(ok))
    if not ok:
        print(f"FAIL  {name}  {info}")


CLEAN = {"terminal.py": "print('ok')\n", "README.md": "# Readme\n", "docs/GUIDE.md": "Guide\n",
         "docs/OPENINDEX_GUIDE.md": "A doc about OpenIndex\n", "docs/patching.md": "How we patch\n",
         "tests/test_x.py": "x = 1\n", "dev/tool.py": "y = 2\n", ".github/workflows/tests.yml": "name: t\n",
         "schedule_x.cmd": "@echo off\r\nrem ok\r\n", "requirements.txt": "pandas\n"}


def git(d, *a):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=test", "-c", "user.email=test@example.invalid", *a],
                          check=True, capture_output=True, text=True).stdout


def write(d, files):
    for name, body in files.items():
        p = d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))


def repo(files, attributes=True, gitignore=None):
    d = Path(tempfile.mkdtemp(prefix="hygiene-test-"))
    temp_dirs.append(d)
    git(d, "init", "-q")
    git(d, "config", "core.autocrlf", "false")
    (d / ".gitignore").write_bytes(gitignore if gitignore is not None else (ROOT / ".gitignore").read_bytes())
    names = [".gitignore"]
    if attributes:
        shutil.copy(ROOT / ".gitattributes", d / ".gitattributes")
        names.append(".gitattributes")
    allf = {**CLEAN, **files}
    write(d, allf)
    git(d, "add", "-f", "--", *names, *allf)
    return d


def rules(problems, path):
    return " | ".join(r for r, p, _ in problems if p == path)


def fp(line):
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


REAL_GUARDS = dict(h.FUNCTIONAL_PATH_GUARDS)
h.FUNCTIONAL_PATH_GUARDS = {}        # synthetic repos have no LIVE-folder guard files unless a test adds them


def run_main(d, *extra):
    return subprocess.run([sys.executable, str(HERE / "check_repo_hygiene.py"), "--repo", str(d), *extra],
                          capture_output=True, text=True)


# 1. A clean repo passes, including the .gitignore must / must-not lists
p = h.check(repo({}))
check("clean repo has no problems", p == [], p)

# 2. Forbidden names are caught by name (placeholder contents only), in any case and nested folder
BAD = {"coinalyze_key.txt": "key or credential", "SERVER.PEM": "key or credential", "wiki.json": "key or credential",
       ".claude/settings.local.json": "local tool settings", ".vscode/settings.json": "local tool settings",
       "data/paper/project.json": "data, learning memory", "tests/data/x.json": "data, learning memory",
       "backups/data/x.csv": "data, learning memory", "cache.sqlite3": "data, learning memory",
       "openindex_checkup.log": "log file", "export.zip": "archive or backup", "notes.7z": "archive or backup",
       "notes.tar.gz": "archive or backup", "terminal.py.bak": "archive or backup",
       "trading-bot-bundle.txt": "bundle, patch", "CODEX_ONBOARDING.md": "bundle, patch",
       "OPENINDEX_NOTES.md": "bundle, patch", "docs/fix.patch": "bundle, patch",
       "LIVE_INSTANCE": "live-only marker", "chart.html": "generated report",
       "terminal (2).py": "Windows duplicate download"}
p = h.check(repo({n: "synthetic placeholder\n" for n in BAD}))
for name, rule in BAD.items():
    check(f"caught {name}", rule in rules(p, name), rules(p, name))
check("tracked-but-ignored reported", "matched by .gitignore" in rules(p, "data/paper/project.json"))

# 3. Allow-list, unusual names, size limit, labels in batch files
p = h.check(repo({"photo.png": b"\x89PNG\r\n\x1a\n\0\0", "notes/todo.md": "todo\n", "docs/odd;name.md": "x\n",
                  "docs/BIG.md": "a" * 1_100_000 + "\n", "start.cmd": "@echo off\n:loop\ngoto loop\n"}))
check("unknown file type caught", "allow-list" in rules(p, "photo.png"), rules(p, "photo.png"))
check("unknown folder caught", "allow-list" in rules(p, "notes/todo.md"), rules(p, "notes/todo.md"))
check("unusual characters caught", "unusual characters" in rules(p, "docs/odd;name.md"), rules(p, "docs/odd;name.md"))
check("file over 1 MB caught", "over 1 MB" in rules(p, "docs/BIG.md"), rules(p, "docs/BIG.md"))
check("label/goto in .cmd caught", "label or goto" in rules(p, "start.cmd"), rules(p, "start.cmd"))

# 4. Symlinks, submodules and other entries that aren't plain files are rejected (and never read)
d = repo({})
blob = subprocess.run(["git", "-C", str(d), "hash-object", "-w", "--stdin"], input=FAKE_TOKEN.encode(),
                      capture_output=True, check=True).stdout.decode().strip()
git(d, "update-index", "--add", "--cacheinfo", f"120000,{blob},docs/link.md")
git(d, "update-index", "--add", "--info-only", "--cacheinfo", "160000," + "1" * 40 + ",vendor")
p = h.check(d)
check("symlink rejected", "unsupported Git entry" in rules(p, "docs/link.md"), rules(p, "docs/link.md"))
check("submodule rejected", "unsupported Git entry" in rules(p, "vendor"), rules(p, "vendor"))
check("symlink target never content-scanned", "secret-shaped" not in rules(p, "docs/link.md"))

# 5. Prohibited and unapproved files are never read: secret-shaped text inside them is not even looked at
d = repo({"coinalyze_key.txt": f"{FAKE_TOKEN}\n{LEAK}\n", "notes/x.md": f"{FAKE_TOKEN}\n",
          "docs/TOKEN.md": f"token = {FAKE_TOKEN}\n"})
p = h.check(d)
key_rules = rules(p, "coinalyze_key.txt")
check("key file reported by name only", key_rules.startswith("key or credential") and "secret-shaped" not in key_rules
      and "personal" not in key_rules and "CRLF" not in key_rules and "LF in" not in key_rules, key_rules)
check("unapproved file not content-scanned", "secret-shaped" not in rules(p, "notes/x.md"), rules(p, "notes/x.md"))
check("approved file is content-scanned", "secret-shaped" in rules(p, "docs/TOKEN.md"), rules(p, "docs/TOKEN.md"))

# 6. Personal paths: new ones caught, placeholders allowed, functional guards pinned to their exact line
GUARDS = {"dev/check_env.py": f'LIVE_DIR = Path(r"{GUARD_PATH}")\n',
          "dev/run_tests.ps1": f"$LiveDir = '{GUARD_PATH}'\n", "dev/setup_venv.ps1": f"$LiveDir = '{GUARD_PATH}'\n"}
h.FUNCTIONAL_PATH_GUARDS = {f: fp(line.rstrip("\n")) for f, line in GUARDS.items()}   # synthetic fingerprints
d = repo({**GUARDS, "docs/LEAK.md": f"see {LEAK}\n", "docs/OK.md": "C:" + "\\Users\\" + "someone" + "\\x\n",
          "docs/UNIX.md": "/home/" + FAKE_USER + "/x\n"})
p = h.check(d)
check("new Windows personal path caught", "personal absolute path" in rules(p, "docs/LEAK.md"), rules(p, "docs/LEAK.md"))
check("new Linux personal path caught", "personal absolute path" in rules(p, "docs/UNIX.md"), rules(p, "docs/UNIX.md"))
check("placeholder user name allowed", rules(p, "docs/OK.md") == "", rules(p, "docs/OK.md"))
for g in GUARDS:
    check(f"approved guard line allowed in {g}", rules(p, g) == "", rules(p, g))
p = h.check(repo({"dev/check_env.py": f'LIVE_DIR = Path(r"{GUARD_PATH}")\nOTHER = r"{LEAK}"\n',
                  "dev/run_tests.ps1": f"$LiveDir = '{GUARD_PATH}'\n$LiveDir = '{GUARD_PATH}'\n",
                  "dev/tool.py": f'LIVE_DIR = Path(r"{GUARD_PATH}")\n'}))
check("other path in a guard file caught", "personal absolute path" in rules(p, "dev/check_env.py"), rules(p, "dev/check_env.py"))
check("guard line twice caught", "more than once" in rules(p, "dev/run_tests.ps1"), rules(p, "dev/run_tests.ps1"))
check("guard line in an unapproved file caught", "personal absolute path" in rules(p, "dev/tool.py"), rules(p, "dev/tool.py"))
# Exact fingerprints: any change to the approved line fails (user name, drive letter, folder, spacing)
ALTERED = {"user name": "C:" + "\\Users\\" + FAKE_USER + "x" + "\\Downloads\\cmd",
           "drive letter": "D:" + "\\Users\\" + FAKE_USER + "\\Downloads\\cmd",
           "folder": "C:" + "\\Users\\" + FAKE_USER + "\\Downloads\\cmd2",
           "separator": "C:" + "/Users/" + FAKE_USER + "/Downloads/cmd"}
for what, alt in ALTERED.items():
    p = h.check(repo({"dev/check_env.py": f'LIVE_DIR = Path(r"{alt}")\n'}))
    check(f"altered guard ({what}) fails", "personal absolute path" in rules(p, "dev/check_env.py"),
          rules(p, "dev/check_env.py"))
p = h.check(repo({"dev/check_env.py": f'LIVE_DIR  = Path(r"{GUARD_PATH}")\n'}))
check("altered guard (spacing) fails", "personal absolute path" in rules(p, "dev/check_env.py"), rules(p, "dev/check_env.py"))
h.FUNCTIONAL_PATH_GUARDS = dict(REAL_GUARDS)                                          # real fingerprints back
check("real guards: exactly the three dev files, SHA-256 fingerprints only",
      sorted(REAL_GUARDS) == ["dev/check_env.py", "dev/run_tests.ps1", "dev/setup_venv.ps1"]
      and all(len(v) == 64 and set(v) <= set("0123456789abcdef") for v in REAL_GUARDS.values()), REAL_GUARDS)
p = h.check(repo(GUARDS))
check("synthetic user name does not match the real fingerprints",
      all("personal absolute path" in rules(p, g) for g in GUARDS), p)
h.FUNCTIONAL_PATH_GUARDS = {}
r = run_main(d)
check("exit code 1 on problems", r.returncode == 1, r.returncode)
check("output never shows the user name", FAKE_USER not in r.stdout + r.stderr)

# 7. Secret-shaped text: caught, and the value is never printed
d = repo({"docs/TOKEN.md": f"token = {FAKE_TOKEN}\n"})
r = run_main(d)
check("secret-shaped text fails the run", r.returncode == 1 and "secret-shaped" in r.stdout, r.stdout)
check("output never shows the token", FAKE_TOKEN not in r.stdout + r.stderr)

# 8. Line endings: CRLF stored without .gitattributes is caught; files must be explicit text + LF
p = h.check(repo({"tool2.py": b"a = 1\r\nb = 2\r\n"}, attributes=False))
check("CRLF in the repo caught", "CRLF" in rules(p, "tool2.py"), rules(p, "tool2.py"))
check("missing .gitattributes rule caught", "text with LF" in rules(p, "terminal.py"), rules(p, "terminal.py"))
p = h.check(repo({"tool3.py": b"a = 1\r\n"}))
check("CRLF normalised to LF by .gitattributes", p == [], p)

# 9. Every outgoing commit is checked: a key added then removed is still caught
d = repo({})
git(d, "commit", "-qm", "base")
base = git(d, "rev-parse", "HEAD").strip()
write(d, {"coinalyze_key.txt": "synthetic placeholder\n"})
git(d, "add", "-f", "coinalyze_key.txt")
git(d, "commit", "-qm", "oops")
git(d, "rm", "-q", "--cached", "coinalyze_key.txt")
git(d, "commit", "-qm", "undo")
check("final tree is clean", h.check(d) == [], h.check(d))
p, revs = h.check_commits(d, f"{base}..HEAD")
check("two outgoing commits checked", len(revs) == 2, revs)
check("key in an intermediate commit caught", any(q.endswith(":coinalyze_key.txt") and "key" in r for r, q, _ in p), p)
r = run_main(d, "--commits", f"{base}..HEAD")
check("commit mode exit code 1", r.returncode == 1, r.stdout)
r = run_main(d, "--commits", "HEAD..HEAD")
check("empty commit range fails closed", r.returncode != 0, r.returncode)
r = run_main(d, "--commits", "no-such-branch..HEAD")
check("unknown range fails closed", r.returncode != 0, r.returncode)

# 10. A weakened or over-broad .gitignore is caught
base_ignore = (ROOT / ".gitignore").read_bytes().replace(b"\r\n", b"\n")
p = h.check(repo({}, gitignore=base_ignore.replace(b"\n*.log\n", b"\n")))
check("dropping *.log caught", any(r.startswith(".gitignore no longer") and q == "openindex_checkup.log"
                                   for r, q, _ in p), p)
p = h.check(repo({}, gitignore=base_ignore + b"\n*.md\n"))
check("over-broad rule caught", any(r.startswith(".gitignore would hide") and q == "README.md"
                                    for r, q, _ in p), p)

# 11. Binary or unsupported encoded content disguised as an allowed text file is rejected, whatever .gitattributes
#     says, and secret-shaped text hidden in it can't slip through as "binary, skipped"
DISGUISED = {"docs/NULBYTE.md": b"note\0" + FAKE_TOKEN.encode() + b"\n", "docs/UTF16.md": ("token " + FAKE_TOKEN).encode("utf-16"),
             "docs/LATIN1.md": "caf\u00e9\n".encode("latin-1"), "tests/test_ctrl.py": b"x = 1\x1b[31m\n",
             "docs/BOM.md": b"\xef\xbb\xbfhello\n", "dev/c1.py": "y = '\u0085'\n".encode("utf-8"),
             "terminal.py": b"\x89PNG\r\n\x1a\n\0\0\0"}
d = repo({**DISGUISED, "docs/UTF8.md": "Multiplication \u00d7 and a dash \u2014 are fine\n"})
p = h.check(d)
for name in DISGUISED:
    check(f"disguised binary caught: {name}", "binary or unsupported" in rules(p, name), rules(p, name))
check("plain UTF-8 with non-ASCII letters allowed", rules(p, "docs/UTF8.md") == "", rules(p, "docs/UTF8.md"))
r = run_main(d)
check("disguised binary fails the run without printing the token", r.returncode == 1 and FAKE_TOKEN not in r.stdout + r.stderr)
p = h.check(repo({"coinalyze_key.txt": b"\0\xff\xfe binary placeholder", "data/x.md": b"\0\0"}))
check("prohibited binary files reported by name only, never read",
      rules(p, "coinalyze_key.txt").startswith("key or credential") and "binary" not in rules(p, "coinalyze_key.txt")
      and "binary" not in rules(p, "data/x.md"), p)

# 12. Nested local settings and other prohibited folders are caught at any depth and in any case
#     (case variants sit under different parent folders so they don't collide on Windows' case-insensitive disk)
NESTED = {"tests/.vscode/helper.py": "local tool settings", "docs/.idea/notes.md": "local tool settings",
          "dev/.claude/settings.local.json": "local tool settings", "docs/.VSCode/x.py": "local tool settings",
          "docs/.Claude/Settings.Local.json": "local tool settings", ".IDEA/x.md": "local tool settings",
          "tests/__pycache__/x.py": "local environment", "dev/.venv/x.py": "local environment",
          "tests/venv/x.py": "local environment", "tests/.Pytest_Cache/x.py": "local environment",
          "docs/.tmp/x.md": "local environment", "tests/ui/.cache/x.py": "local environment",
          "tests/.OpenIndex/x.md": "key or credential", "tests/DATA/x.py": "data, learning memory"}
LEGIT = {"docs/vscode-setup.md": "x\n", "docs/idea-notes.md": "x\n", "tests/test_venv_guard.py": "x = 1\n",
         "dev/claude_settings_notes.py": "x = 1\n", "docs/cache.md": "x\n", "tests/test_data_check.py": "x = 1\n"}
p = h.check(repo({**{n: "synthetic placeholder\n" for n in NESTED}, **LEGIT}))
for name, rule in NESTED.items():
    check(f"nested caught: {name}", rule in rules(p, name), rules(p, name))
for name in LEGIT:
    check(f"legitimate file allowed: {name}", rules(p, name) == "", rules(p, name))

# 13. Windows-incompatible names: reserved device names in any component (with or without an extension), trailing
#     dots and case-only collisions. Windows can't create these files, so they are built as Git tree objects.
def tree_commit(d, files):
    """A commit whose tree holds exactly these files, built with git mktree (no files on disk)."""
    root = {}
    for path, body in files.items():
        node = root
        *dirs, name = path.split("/")
        for part in dirs:
            node = node.setdefault(part, {})
        node[name] = body

    def build(node):
        lines = []
        for name, val in node.items():
            if isinstance(val, dict):
                lines.append(f"040000 tree {build(val)}\t{name}")
            else:
                data = val if isinstance(val, bytes) else val.encode("utf-8")
                sha = subprocess.run(["git", "-C", str(d), "hash-object", "-w", "--stdin"], input=data,
                                     capture_output=True, check=True).stdout.decode().strip()
                lines.append(f"100644 blob {sha}\t{name}")
        # bytes, NUL-separated (-z): text-mode stdin would turn "\n" into "\r\n" on Windows and corrupt the names
        return subprocess.run(["git", "-C", str(d), "mktree", "-z"], input="".join(f"{x}\0" for x in lines).encode("utf-8"),
                              capture_output=True, check=True).stdout.decode("ascii").strip("\0\r\n ")
    return git(d, "commit-tree", build(root), "-m", "fixture").strip()


POLICY = {".gitignore": (ROOT / ".gitignore").read_bytes(), ".gitattributes": (ROOT / ".gitattributes").read_bytes()}
WINBAD = {"docs/CON.md": "Windows-reserved", "docs/nul.txt.md": "Windows-reserved", "tests/Aux.py": "Windows-reserved",
          "COM1.py": "Windows-reserved", "tests/lpt9/x.py": "Windows-reserved", "docs/prn/notes.md": "Windows-reserved",
          "docs/notes.md.": "ends with a dot", "tests/odd./x.py": "ends with a dot",
          "README.md": "letter case", "readme.md": "letter case", "docs/Guide.md": "letter case",
          "docs/guide.md": "letter case", "tests/ui/a.py": "letter case", "tests/UI/b.py": "letter case"}
WINOK = {"docs/console.md": "x\n", "docs/nullable.md": "x\n", "tests/test_com.py": "x = 1\n",
         "dev/auxiliary.py": "x = 1\n", "constraints.txt": "x\n", "docs/CONTRIBUTING.md": "x\n"}
d = repo({})
c = tree_commit(d, {**POLICY, **{n: "synthetic placeholder\n" for n in WINBAD}, **WINOK})
p = h.check_source(d, c)
for name, rule in WINBAD.items():
    check(f"Windows-unsafe name caught: {name}", rule in rules(p, name), rules(p, name))
for name in WINOK:
    check(f"look-alike name allowed: {name}", rules(p, name) == "", rules(p, name))
p, revs = h.check_commits(d, c)
check("commit mode reports Windows-unsafe names", any(q.endswith(":docs/CON.md") for _, q, _ in p), p)

# 14. The .gitignore that is judged is the staged / committed one, and policy files must match what is published
d = repo({})
(d / ".gitignore").write_bytes(POLICY[".gitignore"] + b"\n# local edit, not staged\n")
p = h.check(d)
check("unstaged .gitignore edit fails closed", "differs from the staged" in rules(p, ".gitignore"), rules(p, ".gitignore"))
check("staged .gitignore still judged (matrix passes)", not any(r.startswith(".gitignore ") for r, _, _ in p), p)
d = repo({}, gitignore=POLICY[".gitignore"].replace(b"\n*.log\n", b"\n"))
(d / ".gitignore").write_bytes(POLICY[".gitignore"])          # working copy looks fine, staged copy is weakened
p = h.check(d)
check("weakened staged .gitignore caught despite a good working copy",
      any(r.startswith(".gitignore no longer") and q == "openindex_checkup.log" for r, q, _ in p), p)
check("...and the mismatch is reported", "differs from the staged" in rules(p, ".gitignore"), rules(p, ".gitignore"))
d = repo({})
(d / ".gitattributes").unlink()
p = h.check(d)
check("missing working .gitattributes fails closed", "differs from the staged" in rules(p, ".gitattributes"), p)
d = repo({"dev/check_repo_hygiene.py": "x = 1\n"})
(d / "dev" / "check_repo_hygiene.py").write_bytes(b"x = 2\n")
p = h.check(d)
check("edited checker fails closed", "differs from the staged" in rules(p, "dev/check_repo_hygiene.py"), p)
d = repo({})
git(d, "commit", "-qm", "base")
base = git(d, "rev-parse", "HEAD").strip()
write(d, {"docs/x.md": "x\n"})
git(d, "add", "docs/x.md")
git(d, "commit", "-qm", "next")
(d / ".gitignore").write_bytes(b"# a different working copy\n")
p, revs = h.check_commits(d, f"{base}..HEAD")
check("commit mode: working policy must match the last commit",
      any("differs from the last commit" in r and q == ".gitignore" for r, q, _ in p), p)
check("commit mode: each commit judged with its own committed .gitignore",
      not any(r.startswith(".gitignore no longer") for r, _, _ in p), p)
weak = POLICY[".gitignore"].replace(b"\n*.log\n", b"\n")
d = repo({}, gitignore=weak)
git(d, "commit", "-qm", "older, weaker rules")
base = git(d, "rev-parse", "HEAD").strip()
git(d, "commit", "-qm", "parent", "--allow-empty")
(d / ".gitignore").write_bytes(POLICY[".gitignore"])
git(d, "add", ".gitignore")
git(d, "commit", "-qm", "rules restored")
p, revs = h.check_commits(d, f"{base}..HEAD")
check("an intermediate commit's older .gitignore is not judged by the must-ignore list", p == [], p)
(d / ".gitignore").write_bytes(weak)
git(d, "add", ".gitignore")
git(d, "commit", "-qm", "rules weakened at the tip")
p, revs = h.check_commits(d, f"{base}..HEAD")
check("the last commit's .gitignore is judged by the must-ignore list",
      any(r.startswith(".gitignore no longer") and q.endswith(":openindex_checkup.log") for r, q, _ in p), p)
d = repo({"notes.log": "synthetic placeholder\n"})
global_cfg = d / "global.gitconfig"
global_cfg.write_text("[core]\n\texcludesFile = " + str(d / "global.ignore").replace("\\", "/") + "\n")
(d / "global.ignore").write_text("*.md\n")
os.environ["GIT_CONFIG_GLOBAL"] = str(global_cfg)
try:
    p = h.check(d)
finally:
    del os.environ["GIT_CONFIG_GLOBAL"]
check("personal/global Git ignore settings are not used", not any(r.startswith(".gitignore would hide") for r, _, _ in p)
      and "log file" in rules(p, "notes.log"), p)

# 15. Guard integrity: each approved guard line exactly once in its own file
G = {"dev/check_env.py": f'LIVE_DIR = Path(r"{GUARD_PATH}")', "dev/run_tests.ps1": f"$LiveDir = '{GUARD_PATH}'"}
h.FUNCTIONAL_PATH_GUARDS = {f: fp(line) for f, line in G.items()}
p = h.check(repo({f: f"# header\n{line}\n" for f, line in G.items()}))
check("both guards exactly once: no problems", p == [], p)
CASES = {"line missing": ("dev/check_env.py", "# header\nx = 1\n", "missing"),
         "line replaced": ("dev/check_env.py", "LIVE_DIR = None\n", "missing"),
         "line modified": ("dev/check_env.py", G["dev/check_env.py"].replace("cmd", "cmd2") + "\n", "missing"),
         "line duplicated": ("dev/check_env.py", (G["dev/check_env.py"] + "\n") * 2, "more than once")}
for what, (f, body, rule) in CASES.items():
    p = h.check(repo({"dev/run_tests.ps1": G["dev/run_tests.ps1"] + "\n", f: body}))
    check(f"guard {what} caught", rule in rules(p, f), rules(p, f))
p = h.check(repo({"dev/run_tests.ps1": G["dev/run_tests.ps1"] + "\n"}))
check("guard file missing caught", "missing" in rules(p, "dev/check_env.py"), rules(p, "dev/check_env.py"))
p = h.check(repo({"dev/run_tests.ps1": G["dev/run_tests.ps1"] + "\n", "dev/check_env.py": G["dev/run_tests.ps1"] + "\n"}))
check("guard line in the wrong file caught", "missing" in rules(p, "dev/check_env.py")
      and "personal absolute path" in rules(p, "dev/check_env.py"), rules(p, "dev/check_env.py"))
d = repo({"dev/run_tests.ps1": G["dev/run_tests.ps1"] + "\n"})
c = tree_commit(d, {**POLICY, "dev/run_tests.ps1": G["dev/run_tests.ps1"] + "\n"})
p = h.check_source(d, c)
check("commit mode: missing guard caught", "missing" in rules(p, "dev/check_env.py"), p)
h.FUNCTIONAL_PATH_GUARDS = {}

# 16. Oversized policy files (.gitignore, .gitattributes, the checker) fail by size and are never loaded by the
#     .gitignore evaluation or the policy comparison, in staged and in commit-range mode. An oversized .gitattributes
#     also stops git check-attr (which would load it) for that snapshot.
PAD = b"#" + b"x" * 99 + b"\n"
BIG = {".gitignore": POLICY[".gitignore"] + PAD * 10_001, ".gitattributes": POLICY[".gitattributes"] + PAD * 10_001,
       "dev/check_repo_hygiene.py": b"x = 1\n" + PAD * 10_001}
real_read, real_git = h.read_blobs, h.git
calls = []
h_git_recording = lambda r, *a, **k: (calls.append(a), real_git(r, *a, **k))[1]
for f, body in BIG.items():
    big_sha = subprocess.run(["git", "hash-object", "--stdin"], input=body, capture_output=True,
                             check=True).stdout.decode().strip()
    for mode in ("staged", "commit range"):
        d = repo({})
        git(d, "commit", "-qm", "base")
        base = git(d, "rev-parse", "HEAD").strip()
        write(d, {f: body})                          # working copy identical, so only the size can fail
        git(d, "add", "-f", f)
        read = []
        h.read_blobs = lambda r, shas: (read.extend(shas), real_read(r, shas))[1]
        try:
            if mode == "staged":
                ents = h.entries(d, None)
                snapshot = "--cached"
                calls.clear()
                h.git = h_git_recording
                p = h.check(d)
            else:
                git(d, "commit", "-qm", "oversized policy file")
                ents = h.entries(d, "HEAD")
                snapshot = "--source=" + git(d, "rev-parse", "HEAD").strip()
                calls.clear()
                h.git = h_git_recording
                p, revs = h.check_commits(d, f"{base}..HEAD")
                p = [(r, q.split(":", 1)[1] if ":" in q else q, x) for r, q, x in p]
            h.git = real_git
            attr_calls = [a for a in calls if a and a[0] == "check-attr" and snapshot in a]
            read_by_gitignore, read_by_policy = list(read), []
            read.clear()
            gi = h.check_gitignore(d, ents)
            read_by_gitignore = read_by_gitignore + list(read)
            read.clear()
            pol = h.check_policy(d, ents, "test")
            read_by_policy = list(read)
        finally:
            h.read_blobs, h.git = real_read, real_git
        tag = f"{mode}, oversized {f}"
        if f == ".gitattributes":
            check(f"{tag}: git check-attr never run for this snapshot", attr_calls == [], attr_calls)
            check(f"{tag}: attribute rules reported as skipped", "attribute rules skipped" in rules(p, f), rules(p, f))
        else:
            check(f"{tag}: attributes still evaluated", len(attr_calls) == 1, attr_calls)
        check(f"{tag}: size failure", "file over 1 MB" in rules(p, f), rules(p, f))
        check(f"{tag}: policy comparison fails", "policy file over 1 MB: not compared" in rules(p, f), rules(p, f))
        check(f"{tag}: comparison never loads it", big_sha not in read_by_policy
              and ("not compared" in rules(pol, f)), (read_by_policy, pol))
        check(f"{tag}: check never loads it", big_sha not in read_by_gitignore, len(read_by_gitignore))
        if f == ".gitignore":
            check(f"{tag}: .gitignore evaluation fails", "not evaluated" in rules(p, f), rules(p, f))
            check(f"{tag}: evaluation alone fails without loading it", "not evaluated" in rules(gi, f), gi)
        else:
            check(f"{tag}: .gitignore still evaluated normally",
                  not any(r.startswith(".gitignore ") or "not evaluated" in r for r, _, _ in p), p)

# 17. A valid .gitattributes is still evaluated by git check-attr in both modes: an intact one passes, and one with
#     the *.py rule removed flags the Python file
for broken in (False, True):
    for mode in ("staged", "commit range"):
        attributes = POLICY[".gitattributes"].replace(b"\n*.py            text eol=lf\n", b"\n") if broken \
            else POLICY[".gitattributes"]
        d = repo({})
        git(d, "commit", "-qm", "base")
        base = git(d, "rev-parse", "HEAD").strip()
        write(d, {".gitattributes": attributes, "dev/tool.py": "x = 1\n"})
        git(d, "add", "-f", ".gitattributes", "dev/tool.py")
        calls.clear()
        h.git = h_git_recording
        try:
            if mode == "staged":
                snapshot, p = "--cached", h.check(d)
            else:
                git(d, "commit", "-qm", "valid attributes")
                snapshot = "--source=" + git(d, "rev-parse", "HEAD").strip()
                p, revs = h.check_commits(d, f"{base}..HEAD")
                p = [(r, q.split(":", 1)[1] if ":" in q else q, x) for r, q, x in p]
        finally:
            h.git = real_git
        tag = f"{mode}, valid .gitattributes{' without the *.py rule' if broken else ''}"
        check(f"{tag}: git check-attr runs for this snapshot",
              len([a for a in calls if a and a[0] == "check-attr" and snapshot in a]) == 1, calls)
        if broken:
            check(f"{tag}: Python file flagged", "not marked as text" in rules(p, "dev/tool.py"), p)
        else:
            check(f"{tag}: passes", p == [], p)

for d in temp_dirs:
    shutil.rmtree(d, onexc=lambda f, path, e: (os.chmod(path, stat.S_IWRITE), f(path)))
print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
