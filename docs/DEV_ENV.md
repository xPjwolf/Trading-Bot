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
- Until then, tests run only in GitHub Actions (Linux and Windows, Python 3.13, same pins).

## Updating a pin

Edit `constraints.txt` in a "bump constraints" pull request, re-run `setup_venv.ps1`, commit the new inventory, and get green CI and the owner's approval. Live's own packages are not changed by this. That would be part of a separately approved deployment.

## Undo

Delete the `.venv` and `.tmp` folders. Nothing else depends on them, and live is not affected.
