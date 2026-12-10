# Development Python environment (DEV only)

How the Git checkout (`C:\Users\pwolf\Documents\GitHub\Trading-Bot`) gets its own Python packages without touching the live terminal's Python. Nothing here runs in, or is deployed to, the live folder.

## What it is

- **Interpreter:** the PC's existing Microsoft Store Python 3.13, the same one live uses. No other Python is installed.
- **`.venv/`** inside the checkout holds every package. A virtual environment switches off the user's shared site-packages (where live's packages live), so live's packages are invisible to DEV and DEV installs can't land there.
- **`constraints.txt`** pins every package, including the indirect ones, to the exact versions live runs today. `requirements.txt` stays unchanged: it lists *what* is needed, `constraints.txt` says *which version*.
- **`dev/`** holds the tools: `setup_venv.ps1` (create or update `.venv`), `check_env.py` (isolation and pin check), `run_tests.ps1` (test wrapper, switched off for now) and `inventory-windows-py313.txt` (the resolved package list on Windows).
- `dev/`, `constraints.txt`, `.venv/` and `.tmp/` are outside the deployment's allowed paths (`docs/DEPLOY.md`), so they never reach live.

## Set up or update

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File dev\setup_venv.ps1
```

The script stops unless all of these hold: it is not the live folder; Python 3.13 is found at its full path; the new `.venv` is isolated (its own prefix, user site off, pip pointing inside `.venv`) **before** anything is installed. It then installs wheels only (`--only-binary=:all:`), runs `pip check`, checks every pin and rewrites `dev/inventory-windows-py313.txt`. pip settings (`PIP_REQUIRE_VIRTUALENV`, ignoring all `pip.ini` files) are set for the script's own process only, never as Windows variables.

Rules: always call `.venv\Scripts\python.exe` by its path. Never use bare `python` or `pip` for DEV work, never `--user`, never upgrade the shared pip.

Known and harmless: the Store Python sets `PYTHONUSERBASE` inside every process it starts. `check_env.py` reports it as a warning, since the user site is off in `.venv` and pip refuses `--user` there.

## Tests

- **Local test runs are switched off** until the planned `LIVE_INSTANCE` safety guards are built and independently reviewed. `dev\run_tests.ps1 -SelfCheck` only checks the environment; without `-SelfCheck` it refuses (exit code 2). Switching it on takes a reviewed pull request the owner merges.
- When switched on, the wrapper removes variables that point at shared services (OneDrive, `BACKUP_CLOUD_DIR`, `OPENINDEX_WIKI_*`), moves the home and temp folders into `DEV\.tmp\run-<time>` and deletes them afterwards. **This is a safety catch against accidents, not a security sandbox.** Code can still reach real folders by absolute path. The real protection is the `LIVE_INSTANCE` guards.
- Until then, tests run only in GitHub Actions (Linux and Windows, Python 3.13, same pins).

## Updating a pin

Edit `constraints.txt` in a "bump constraints" pull request, re-run `setup_venv.ps1`, commit the new inventory, and get green CI and the owner's approval. Live's own packages are not changed by this. That would be part of a separately approved deployment.

## Undo

Delete the `.venv` and `.tmp` folders. Nothing else depends on them, and live is not affected.
