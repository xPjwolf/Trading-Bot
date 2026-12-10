# Deploying to the live terminal

This page says how a reviewed change reaches the live folder (`%USERPROFILE%\Downloads\cmd`) and how to undo it.

> **Status: deployments are NOT allowed yet.** The safeguards below are planned but not built, tested or independently audited. Until they are, nobody deploys, and nobody falls back to the old way of copying files straight into the live folder. The `/deploy` command will only be created once these safeguards pass an independent audit.

## Ground rules

- **One way only:** a merged, tagged commit on GitHub goes to the live folder. Never live to development, never automatic, never on a timer.
- **Owner approval for each deployment**, naming the exact tag. Approval for one deployment doesn't cover the next.
- **Trading data and learning memory are never part of a deployment.** `data/`, `backups/`, key files, `LIVE_INSTANCE`, `DEPLOYED_VERSION` and local notes are never written, moved or deleted by a deployment.
- **Restoring data or learning memory is never automatic.** It needs its own owner approval naming what to restore and from which day, separate from any code deployment or rollback.
- Only the files on the approved list are touched. A deployment never copies "every file in the repo".

## 1. The approved file list (manifest)

Every pull request that should reach live lists its files. At deployment time the manifest is built from Git and must match that list.

- **Allowed paths** (can be deployed): top-level `*.py`, `*.cmd`, `*.md`, `requirements.txt`, and files under `docs/` and `tests/`.
- **Never deployed:** `.github/`, `.gitignore`, `.gitattributes`, development-only files (for example a future `constraints.txt` or `.venv`), anything under `data/` or `backups/`, key patterns (`*_key.txt`, `*.key`, `*.pem`, `.env*`, `secrets*`, `api_keys*`), `LIVE_INSTANCE`, `DEPLOYED_VERSION`.
- The manifest has four parts, from `git diff --name-status <deployed tag> <new tag>` limited to the allowed paths:
  - **Added** files (new in live).
  - **Changed** files.
  - **Deleted** files: removed from live only if the owner approves each one by name. Otherwise they stay in place.
  - **Renamed** files: treated as "add the new name" plus "delete the old name", so the old name also needs the owner's OK before it is removed.
- The owner sees the manifest before approving. Anything outside the allowed paths stops the deployment.

## 2. First deployment: setting the baseline

There is no "last deployed tag" yet, so the first deployment starts by recording what live is running today.

1. For every allowed-path file in live, compute its Git hash (`git hash-object --no-filters <file>`) and compare it with the tag the owner names as the baseline (normally the audited baseline commit `0ca21faa`).
2. Sort every file into one of the classes in "What counts as drift" below, and write the result into a **baseline report**: deployable files that match, deployable files that differ, unexpected deployable files only in live, files only in Git, and (listed for information only) expected local-only material.
3. If every deployable file matches and nothing unexpected is found, the baseline tag becomes the "deployed tag", written in `DEPLOYED_VERSION`, and normal deployments can begin. Expected local-only material and expected absences (such as `.github/workflows/`) never block the baseline.
4. If any deployable file differs or is unexpected, stop and show the owner (see "Drift" below). No files are changed during baselining.

## 3. Drift: live files that changed unexpectedly

Before every deployment, check that each file on the manifest (and every allowed-path file in live) still matches the deployed tag.

### What counts as drift

Every file in live, and every file in the tag, falls into exactly one class:

| Class | Examples | Drift? |
|---|---|---|
| **Deployable source, matches the tag** | `terminal.py` with the same Git hash | No |
| **Deployable source, modified** | an allowed-path file whose hash differs from the tag | **Yes** |
| **Unexpected deployable file** (in live, allowed path, not in the tag, not on the local-only list) | a stray `helper.py`, a "file (2).py" duplicate | **Yes** |
| **Expected local-only material** | `data/`, `backups/`, key files, `LIVE_INSTANCE`, `DEPLOYED_VERSION`, owner notes and documents on the local-only list | No (listed for information, never touched) |
| **Ignored runtime artifacts** | untracked files matched by `.gitignore` (never a file that is in the tag): `chart.html`, `backtest_report.html`, `backtest_trades.csv`, `*.zip`, `__pycache__/`, logs | No (never touched) |
| **Intentionally absent from live** | `.github/` (including `.github/workflows/tests.yml`), `.gitignore`, `.gitattributes`, development-only files | No: these are never deployed, so their absence is expected |
| **Deployable file in the tag but missing from live** | an allowed-path file that was deleted by hand | **Yes** |

- The **local-only list** lives in the deployment tool (and is shown to the owner with every manifest). Adding a file to it needs the owner's OK. An untracked file matching a `.gitignore` pattern counts as an ignored runtime artifact automatically, except Windows duplicates such as "file (2).py", which are always reported as unexpected so they get cleaned up.
- **Three different things, never mixed:**
  - **Tracked source:** every file in the tag. It is always deployable source and always drift-checked, even if a `.gitignore` pattern happens to match its name. An ignore rule never exempts tracked source from verification.
  - **Approved local-only files:** named one by one on the local-only list with the owner's OK (for example the owner's notes such as `CODEX_ONBOARDING.md`, `OPENINDEX_*.md`, `trading-bot-bundle.txt`, plus `data/`, `backups/`, key files, `LIVE_INSTANCE`, `DEPLOYED_VERSION`). Never deployed, moved or deleted.
  - **Ignored files:** untracked files `.gitignore` keeps out of Git. Being ignored only keeps them off GitHub; it does not put them on the local-only list.
- Only the three "Yes" classes are **drift**. Possible causes: an old direct edit, a duplicate download, a manual fix.
- On drift: **stop.** Copy the drifted files into the deployment backup folder (below), show the owner the list and the differences, and wait. The owner decides whether to keep the live version (it then has to go through a pull request first) or to let the deployment replace it.
- Drift is never fixed silently.

## 4. Deployment steps

1. **Pre-checks:** the tag is merged into `main` and CI is green for it. The review is done. The manifest and drift check are clean. The live backup status is OK (less than 24 hours old).
2. **Pause scheduled work:** the owner disables the "Trading-Bot OpenIndex checkup" task in Task Scheduler (or separately approves Claude doing it), and checks that no run is in progress. Runs fire at :14 and :44 past the hour.
3. **Stop the terminal:** the owner stops `terminal.py` (Ctrl+C), which also stops its backup, data-check and weekly-review jobs.
4. **Stage:** export the tag with `git archive` into a temporary staging folder outside both the live and development folders. Check every staged file's hash against the tag.
5. **Back up:** copy the current live version of every file that will be changed or deleted into `backups\code-<deployed tag>-<date>\`, with a list of their hashes. Code only: no data, no keys. Check that every **added** file does not exist in live yet. If one does (a name collision with a local file), stop and show the owner: a deployment never overwrites a file it can't restore.
6. **Write a journal:** create `backups\code-<deployed tag>-<date>\deploy-journal.txt` listing each planned step and each file's action (**added**, **changed** or **deleted**) with its expected hash. Tick each one off as it finishes, so a half-finished deployment can always be found and undone. For each added file, record that it was created by this deployment.
7. **Copy:** for each added or changed file, write it as a temporary file in the same live folder, then rename it over the target (a file is never half-written). Delete only the files the owner approved by name.
8. **Verify:** every deployed live file's `git hash-object --no-filters` equals the tag's version, N out of N. Then write the tag and commit SHA into `DEPLOYED_VERSION`.
9. **Restart:** the owner starts `terminal.py` and checks that the page opens, the bot panel loads and Project shows its usual state. Then re-enable the scheduled task and check that its next run ends with result 0.
10. **Record:** add a "deployed" comment on the pull request. If a bot's rules changed, write the experiment-log entry, with the owner's approval (it is an OpenIndex write).

## 5. If a deployment fails partway

- **Stop at the first error.** Don't continue and don't retry blindly.
- Read the deploy journal to see which files were already added, replaced or deleted, including any temporary files left from a copy that was cut off.
- **Changed and deleted files:** put each one back from the backup folder, using the same temp-then-rename copy. Check each one's hash against the backup list.
- **Added files:** remove each file the journal records as created by this deployment, but only if its hash still matches the tag's version (or it is this deployment's own leftover temporary file). If a hash doesn't match, leave the file, stop and show the owner.
- **Never remove anything else:** pre-existing local-only files, owner notes, key files, `LIVE_INSTANCE`, `DEPLOYED_VERSION`, `data/`, `backups/`, runtime artifacts and learning memory are never deleted or overwritten by a rollback, even if a name looks related.
- When done, live must match the backup list plus the old tag, N out of N, with no extra files from the interrupted deployment.
- Leave the scheduled task paused and the terminal stopped until the hash check passes. Then restart and re-enable, and tell the owner what happened.
- `DEPLOYED_VERSION` is only updated after step 8 succeeds, so after a failure it still names the old tag.

## 6. Rolling back a finished deployment

1. The owner approves the rollback.
2. Pause the scheduled task, then stop the terminal.
3. Copy the files from `backups\code-<previous tag>-<date>\` back (temp-then-rename). Remove files that this deployment **added** (only those the journal records as created by it, and only if their hash still matches the deployed tag), after listing them for the owner. The same "never remove anything else" rule as in section 5 applies. Files this deployment **deleted** come back from the same backup folder.
4. Verify the hashes against the previous tag, then set `DEPLOYED_VERSION` back to it.
5. Restart the terminal, re-enable the task and check its next run.

**Undoing a merged pull request in Git** (separate from rolling back live files): it always takes its own reviewed pull request and the owner's approval. Our merge method is squash and merge, so the change is one ordinary commit: undo it with `git revert <squash commit>` (no `-m 1`). Only a true merge commit needs `git revert -m 1 <merge commit>`. Never rewrite history or force-push.

A code rollback **never** restores trading data or learning memory. If data looks wrong after a deployment, stop and ask the owner for a separate approval that names what to restore (from OneDrive `Trading-Bot backups\history\<day>`, kept 7 days) with the terminal stopped.

## 7. Safeguards to build before the first deployment

These are planned, not built. Each needs its own pull request, tests, an independent audit and owner approval:

- A development Python environment with pinned versions, so tests are reproducible.
- The `LIVE_INSTANCE` marker and the guards that stop development copies from writing to OneDrive, OpenIndex or Task Scheduler (a safety catch, not a security boundary).
- A manifest, drift, staging and verification script that does steps 1-8 above. It is run by hand only, never on a schedule.
- Stronger Project control-group tests (source integrity plus behaviour on several fixed practice scenarios, compared with the audited baseline).
- After all of these: the `/deploy` command, then a supervised first deployment that sets the baseline.
