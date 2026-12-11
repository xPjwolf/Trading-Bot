# Development Python environment (DEV only)

How the Git checkout (`%USERPROFILE%\Documents\GitHub\Trading-Bot`) gets its own Python packages without touching the live terminal's Python. Nothing here runs in, or is deployed to, the live folder.

## What it is

- **Interpreter:** the PC's existing Microsoft Store Python 3.13, the same one live uses. No other Python is installed.
- **`.venv/`** inside the checkout holds every package. A virtual environment switches off the user's shared site-packages (where live's packages live), so live's packages are invisible to DEV and DEV installs can't land there.
- **`constraints.txt`** pins every package, including the indirect ones, to the exact versions live runs today. `requirements.txt` stays unchanged: it lists *what* is needed, `constraints.txt` says *which version*.
- **`dev/`** holds the tools: `setup_venv.ps1` (create or update `.venv`), `check_env.py` (folder, isolation and package checks), `test_check_env.py` (CI checks of those safeguards), `run_tests.ps1` (test wrapper, switched off for now), `inventory-windows-py313.txt` (the resolved package list on Windows, no personal paths), and `check_repo_hygiene.py` + `test_check_repo_hygiene.py` (the mandatory pre-publication check, also run in CI, that keeps keys, data, logs, bundles, personal paths and CRLF out of the public repo; see CLAUDE.md "Before publishing").
- `dev/`, `constraints.txt`, `.venv/` and `.tmp/` are outside the deployment's allowed paths (`docs/DEPLOY.md`), so they never reach live.

## Repository hygiene check: known limitations (backlog)
`dev/check_repo_hygiene.py` does not yet check these; each needs its own reviewed change:
- **F1** hidden Unicode in text (bidirectional overrides, zero-width characters).
- **F2** commit messages, author/committer names and emails, tag messages (reviewed by hand before every push, CLAUDE.md "Before publishing").
- **F3** personal identifiers other than home-folder paths: email addresses, other drives, UNC paths.
- **F4** secrets other than the five recognised token shapes (generic high-entropy strings, unknown key formats such as a Coinalyze key). Name rules and never reading key files remain the main protection.

## Set up or update

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File dev\setup_venv.ps1
```

The script stops unless all of these hold: it is not the live folder; the DEV folder, every parent folder and `.venv` are plain folders (no junctions or symlinks), the folder is not inside OneDrive and Git agrees it is the checkout's top folder (checked **before** `.venv` is created or updated); Python 3.13 is found at its full path; the new `.venv` is isolated (its own prefix, user site off, pip pointing inside `.venv`) **before** anything is installed. It then installs wheels only (`--only-binary=:all:`), runs `pip check`, checks every pin and rewrites `dev/inventory-windows-py313.txt`. pip settings (`PIP_REQUIRE_VIRTUALENV`, ignoring all `pip.ini` files) are set for the script's own process only, never as Windows variables.

Rules: always call `.venv\Scripts\python.exe` by its path. Never use bare `python` or `pip` for DEV work, never `--user`, never upgrade the shared pip.

Known and harmless: the Store Python sets `PYTHONUSERBASE` inside every process it starts. `check_env.py` reports it as a warning, since the user site is off in `.venv` and pip refuses `--user` there.

## Package checks (platform-aware)

`check_env.py` works out which packages are needed on *this* machine: it starts from `requirements.txt` and follows each package's declared requirements, evaluating their platform markers. Every needed package must be installed and pinned at exactly its version; anything else installed (except pip) is a failure; a pin that this platform doesn't need must carry a platform marker that is false here (for example `tzdata` is Windows-only), otherwise it is a stale pin. Nothing is downgraded to a warning. Windows and Linux therefore install different sets, but each must be complete and fully pinned. `dev/test_check_env.py` proves these rules with synthetic package lists and throwaway folders in GitHub Actions.

## Tests

- **Local test runs are switched off** until the planned `LIVE_INSTANCE` safety guards are built and independently reviewed. `dev\run_tests.ps1 -SelfCheck` only checks the environment; without `-SelfCheck` it refuses (exit code 2). Switching it on takes a reviewed pull request the owner merges.
- When switched on, the wrapper removes variables that point at shared services (OneDrive, `BACKUP_CLOUD_DIR`, `OPENINDEX_WIKI_*`), moves the home and temp folders into `DEV\.tmp\run-<time>` and deletes them afterwards. **This is a safety catch against accidents, not a security sandbox.** Code can still reach real folders by absolute path. The real protection is the `LIVE_INSTANCE` guards.
- Until then, tests run only in GitHub Actions (Linux and Windows, Python 3.13, same pins). Since PR B1 the runner itself refuses anywhere else (see below).

## Test isolation guard (Phase 7, PR B1)

Tests run **only** through `tests/run_all.py` in GitHub Actions. Design (code: `tests/_isolation.py`, `tests/_guard/bootstrap.py`, `tests/check_entrypoints.py`):

- **Runner gate** (`activate_runner`): `live_guard` must say DEV, no key-like file in the repo folder, `GITHUB_ACTIONS` and `CI` both `true`, `GITHUB_WORKSPACE` is this checkout (path and file identity), `RUNNER_TEMP` exists, is no link, passes `destination_problems()` and is outside the repo. Then a synthetic root `RUNNER_TEMP/trading-bot-tests-<random>` (exclusive, validated, token file holding the root's identity and the bootstrap's realpath/identity/SHA-256), the audit hook, a self-test (this hook must refuse a forbidden write and a forbidden program start) and a proof file. Any failure: exit 2, nothing started.
- **Every test and every permitted Python child** runs as `[python, tests/_guard/bootstrap.py, <target.py>, args]`. The bootstrap activates the guard (token + root identity, DEV, hook, self-test, exclusive proof file) **before** the target is read; any failure, including the guard module failing to load: one line `test guard failed to activate: ...` and exit 97. The test's first statement (`ensure_active()`, directly or via `tests/_setup.py`) refuses with exit 2 when the process wasn't started that way, so `python tests/test_x.py` never runs a test. A file counts as passed only with exit 0, a complete result line **and** its proof file.
- **Audit-hook policy** in each guarded process: writes only inside the synthetic root (realpath + file identity, no link or junction on the way; temp and HOME redirected there); reads of key-like names (`*_key.txt`, `*.key`, `*.pem`, `.env*`, `wiki.json`, `.openindex/`, `LIVE_INSTANCE`, `DEPLOYED_VERSION`) and of folders holding `LIVE_INSTANCE` refused outside the root, checked on both the path as supplied and where it really leads (a path is exempt only if it is in the root and really stays there); network only to loopback, never ports 8765-8799, and only to a listening socket this same process bound, matched on address, address family and port; programs only P1 runner -> test, P2 test -> Python child (`weekly_review.py --root <inside root>` or a script inside the root), P3 read-only git (`diff`, `rev-parse`, `status`, `ls-files`, `log`; no `-c`/`-C`/`--git-dir`/`--work-tree`/`--output`...; no `GIT_*`), P4 Windows `cmd /c mklink /J` inside the root, and P5 Windows `fsutil file setCaseSensitiveInfo <folder inside root> enable` (P4/P5: the program named by its exact absolute System32 path, every path argument exact and absolute with a drive letter, so the child's working folder can't change what is checked) (test_live_guard's real case-sensitivity check). A launch whose guard token differs from the parent's is refused at Popen.
- **Inventory**: `tests/_guard/inventory.md` classifies every Python file under `tests/` and `dev/test_*.py` (65 entries); `check_entrypoints.py` (its own workflow step) and `test_isolation.py` reconcile it with the checkout.
- **Import time**: `fetch_candles.py`, `record_orderbook.py` and `backtest.py` no longer run `pip install` when a package is missing; they raise `ImportError` with the install command. Browser/UI tests (`tests/ui/`) are switched off until PR B3 (`tests/ui/_ui_blocked.py`, exit 2).

**Verified by B1 tests (CI, Ubuntu and Windows):** direct runs of every listed entry point refuse before any project import (sentinel after the guard absent, `-X importtime` clean, controls before the guard written); a failed guard load or activation stops the bootstrap before the target's first statement (F1-F3), and the valid control runs it (C1); a failed runner gate or unsafe `RUNNER_TEMP` starts no child and makes no root (R1, R2) and the valid control runs both sentinel tests (RC); a bootstrap changed or deleted after the runner recorded it is refused before launch; the network, program-start, file-system and cleanup cases in `tests/test_isolation.py`; the OneDrive registry table (`tests/test_live_guard.py`); import-time installs are gone and imports have no side effects (`tests/test_import_safety.py`); the inventory matches the checkout.

**Not claimed:** that every write, connection or program start is intercepted (only Python-level operations that raise the listed audit events, in guarded processes); native code and C extensions (e.g. pyarrow writing parquet), ctypes calls, programs started by allowed programs (git helpers, cmd), anything outside Python; `os.open` with a folder handle is judged relative to the current folder; resistance to deliberate bypass (CI variables can be faked; same-user access to LIVE files remains possible; a Python target started outside the runner and bootstrap); time-of-check/time-of-use gaps; that audit hooks can't be removed or evaded; the runner's hook self-test failure path other than by its in-process unit test; performance figures; the OneDrive "account without UserFolder = no folder" assumption on the owner's PC (a separate pre-deployment decision, O-2).

## Updating a pin

Edit `constraints.txt` in a "bump constraints" pull request, re-run `setup_venv.ps1`, commit the new inventory, and get green CI and the owner's approval. Live's own packages are not changed by this. That would be part of a separately approved deployment.

## Undo

Delete the `.venv` and `.tmp` folders. Nothing else depends on them, and live is not affected.
