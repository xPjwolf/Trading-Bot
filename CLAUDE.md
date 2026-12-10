# CLAUDE.md: briefing for working on this repo (kept short: it's loaded every turn)

## Who / what
- The owner runs a **paper-trading crypto terminal** (BTC, ETH, SOL, ZEC; charts, order books, futures data, 8 paper bots, journal) on a Windows PC at `C:\Users\pwolf\Downloads\cmd`. Paper money only: no exchange keys or real orders.
- The owner isn't a programmer, and often reads on a phone. Use plain language, lead with the outcome, keep replies short, use bullets. Give **finished, tested files**, not snippets.
- GitHub: `xPjwolf/Trading-Bot` holds the code. It is intentionally **public** so other AIs can review it; raw trading data, learning memory and credentials stay local. The owner's folder holds code plus `data/`.
- **How each file works, the key behaviours to preserve and the test details are in `docs/ARCHITECTURE.md`.** Before changing a file, grep that file for its row (e.g. `grep -n "record_orderbook" docs/ARCHITECTURE.md`); don't read it all unless the change is broad. Keep it up to date when behaviour changes.

## Hard rules
- **Never read, print, commit or ask for `coinalyze_key.txt`** or any other key. The owner must never paste keys into chat. Never suggest turning on withdrawals for exchange API keys.
- `data/` never goes to GitHub. `backup_data.py` mirrors it daily to OneDrive (never key files).
- Never run the fake world or tests against the owner's real `data/` (`tests/ui/run_fake.py` uses a sandbox copy).
- Never change the bots' strategy, entries/exits, brains or other decision-making unless the owner asks for exactly that. Project is the control group and its decisions must stay identical (`tests/test_review_fixes.py`).

## Saving tokens (owner's request, Dec 2026)
- Search before reading: `grep -n` / `sed -n` the part you need. `terminal.py`, `project_clones.py`, `journal.py` and `trade_brain.py` are large; never read them whole.
- `python tests/run_all.py` prints only failures plus one total line (`-v` lists every file). After a failure, re-run only that test file while fixing.
- Browser tests (`tests/ui/`) only when the page changed.
- Short chat summaries by default. Write a doc/scorecard only when the owner asks for one.
- No subagents unless the owner asks.
- Owner's commands: `/checkup`, `/improve`, `/ship`. **Whenever a new command (skill) is created, add a row to the cheat sheet** at `/mnt/project-files/tokens/Commands.md` (the project Library) and to the list here.

## OpenIndex (shared memory between sessions)
- **Only before editing code or bot rules** (skip for questions and advice): run `npx @openindex/openindexwiki list -o me` and `read trading_bot_ops_ogx0zh` (private channel `trading-bot-ops`) for open findings and claimed tasks; `get <slug>` only the page you need. The owner's key lives in `~/.openindex/`: never read or print it.
- Pages: `trading-bot_architecture_rules`, `trading-bot-journal-summary` (scoreboard, refreshed by `python sync_openindex.py`) and `trading-bot_experiment_log`. **Read the experiment log before suggesting a rule change, and add an entry (free edit) whenever a bot's rules change.**
- Post data anomalies with `--label kind=finding`; claim maintenance work with `--task --label kind=task` (never `terminal.py` during a live session). Everything `--private`. Never upload `data/` files, trade lists or keys: only `sync_openindex.py`'s summary numbers.
- A new page or channel costs 10¢ of credits (editing is free); real money top-ups are for the owner only.

## Delivering changes (do all of this every time)
1. Edit and test in a clone of this repo (`git fetch` + merge `origin/main` first: other sessions push too).
2. `python tests/run_all.py` must pass. If the page changed, also run the browser tests in `tests/ui/` (see their README).
3. Write the changed files into the owner's folder: request folder access to `C:\Users\pwolf\Downloads\cmd`, then write with the device commit tool using the mtime guard (writing in place avoids Windows' "file (2).py" duplicates).
4. Commit and push to `main` with a plain-language message. GitHub Actions runs the tests (green check / red X).
5. Tell the owner to restart `terminal.py` if Python files changed.

## Open ideas (only when the owner asks)
- **Avellaneda-Stoikov market maker:** reviewed, but needs data we don't collect (trade prints / L2 deltas, queue position).
- **Auto-restart for terminal.py:** deferred by the owner. If built: wait before restarting, give up after 3 failed starts an hour and alert, and allow one copy only.
