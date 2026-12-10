# Deploying to the live terminal

This page says how a reviewed change reaches the live folder (`C:\Users\pwolf\Downloads\cmd`) and how to undo it.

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
2. Write the result into a **baseline report**: files that match, files that differ, files only in live, files only in Git.
3. If everything matches, the baseline tag becomes the "deployed tag", written in `DEPLOYED_VERSION`, and normal deployments can begin.
4. If anything differs, stop and show the owner (see "Drift" below). No files are changed during baselining.

## 3. Drift: live files that changed unexpectedly

Before every deployment, check that each file on the manifest (and every allowed-path file in live) still matches the deployed tag.

- A live file that doesn't match, or an unknown extra code file, is **drift**. Possible causes: an old direct edit, a "file (2).py" duplicate, a manual fix.
- On drift: **stop.** Copy the drifted files into the deployment backup folder (below), show the owner the list and the differences, and wait. The owner decides whether to keep the live version (it then has to go through a pull request first) or to let the deployment replace it.
- Drift is never fixed silently.

## 4. Deployment steps

1. **Pre-checks:** the tag is merged into `main` and CI is green for it. The review is done. The manifest and drift check are clean. The live backup status is OK (less than 24 hours old).
2. **Pause scheduled work:** the owner disables the "Trading-Bot OpenIndex checkup" task in Task Scheduler (or separately approves Claude doing it), and checks that no run is in progress. Runs fire at :14 and :44 past the hour.
3. **Stop the terminal:** the owner stops `terminal.py` (Ctrl+C), which also stops its backup, data-check and weekly-review jobs.
4. **Stage:** export the tag with `git archive` into a temporary staging folder outside both the live and development folders. Check every staged file's hash against the tag.
5. **Back up:** copy the current live version of every file that will be changed or deleted into `backups\code-<deployed tag>-<date>\`, with a list of their hashes. Code only: no data, no keys.
6. **Write a journal:** create `backups\code-<deployed tag>-<date>\deploy-journal.txt` listing each planned step. Tick each one off as it finishes, so a half-finished deployment can always be found and undone.
7. **Copy:** for each added or changed file, write it as a temporary file in the same live folder, then rename it over the target (a file is never half-written). Delete only the files the owner approved by name.
8. **Verify:** every deployed live file's `git hash-object --no-filters` equals the tag's version, N out of N. Then write the tag and commit SHA into `DEPLOYED_VERSION`.
9. **Restart:** the owner starts `terminal.py` and checks that the page opens, the bot panel loads and Project shows its usual state. Then re-enable the scheduled task and check that its next run ends with result 0.
10. **Record:** add a "deployed" comment on the pull request. If a bot's rules changed, write the experiment-log entry, with the owner's approval (it is an OpenIndex write).

## 5. If a deployment fails partway

- **Stop at the first error.** Don't continue and don't retry blindly.
- Read the deploy journal to see which files were already replaced or deleted.
- Put back exactly those files from the backup folder, using the same temp-then-rename copy. Check each one's hash against the backup list.
- Leave the scheduled task paused and the terminal stopped until the hash check passes. Then restart and re-enable, and tell the owner what happened.
- `DEPLOYED_VERSION` is only updated after step 8 succeeds, so after a failure it still names the old tag.

## 6. Rolling back a finished deployment

1. The owner approves the rollback.
2. Pause the scheduled task, then stop the terminal.
3. Copy the files from `backups\code-<previous tag>-<date>\` back (temp-then-rename). Remove files that this deployment **added**, after listing them for the owner. Files this deployment **deleted** come back from the same backup folder.
4. Verify the hashes against the previous tag, then set `DEPLOYED_VERSION` back to it.
5. Restart the terminal, re-enable the task and check its next run.

A code rollback **never** restores trading data or learning memory. If data looks wrong after a deployment, stop and ask the owner for a separate approval that names what to restore (from OneDrive `Trading-Bot backups\history\<day>`, kept 7 days) with the terminal stopped.

## 7. Safeguards to build before the first deployment

These are planned, not built. Each needs its own pull request, tests, an independent audit and owner approval:

- A development Python environment with pinned versions, so tests are reproducible.
- The `LIVE_INSTANCE` marker and the guards that stop development copies from writing to OneDrive, OpenIndex or Task Scheduler (a safety catch, not a security boundary).
- A manifest, drift, staging and verification script that does steps 1-8 above. It is run by hand only, never on a schedule.
- Stronger Project control-group tests (source integrity plus behaviour on several fixed practice scenarios, compared with the audited baseline).
- After all of these: the `/deploy` command, then a supervised first deployment that sets the baseline.
