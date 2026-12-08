# CLAUDE.md: briefing for working on this repo

## Who / what
- The owner runs a **paper-trading crypto terminal** on a Windows PC: `C:\Users\pwolf\Downloads\cmd`.
  - It covers BTC, ETH, SOL and ZEC, with live charts, combined order books, futures data, 2 bots and a journal.
  - It's paper money only. No exchange keys or real orders.
- The owner isn't a programmer. Explain in plain language. Give **finished, tested files**, not snippets or instructions to edit code.
- Mobile-friendly replies: lead with the outcome, keep it short, and use bullets for lists.
- GitHub: `xPjwolf/trading-bot` (private). This repo holds the code; the owner's folder holds code plus data.

## Hard rules
- **Never read, print, commit or ask for `coinalyze_key.txt`** or any other key, even in a private repo. The owner must never paste keys into chat.
- Never suggest turning on withdrawals for exchange API keys.
- `data/` (candles, order books, futures, paper accounts and journal) never goes to GitHub. The terminal backs it up daily with `backup_data.py` (zip in `backups/` + copy in `OneDrive/Trading-Bot backups`, never key files).
- Never run the fake world or tests against the owner's real `data/`. `tests/ui/run_fake.py` copies the code into a sandbox for this reason.

## Delivering changes (do all of this every time)
1. Edit and test in a clone of this repo.
2. Run `python tests/run_all.py`; all of it must pass. If the page changed, also run the browser tests in `tests/ui/` (see their README).
3. Write the changed files into the owner's folder. This needs folder access via the device tools: request `C:\Users\pwolf\Downloads\cmd`, then write with the commit tool, using the mtime guard. Windows renames duplicate downloads, e.g. "fetch_candles (2).py", which is why we write files in place.
4. Commit and push to `main` with a plain-language message. GitHub Actions runs the tests, and the result shows as a green check or red X.
5. Tell the owner to restart `terminal.py` if Python files changed.

## How it works (one process, `python terminal.py`, page at http://localhost:8765)
| File | Role |
|---|---|
| `terminal.py` | Threads: a candle worker per coin, a book worker per exchange, the Coinalyze worker, a PaperBot per bot, and the data-check worker. It's an HTTP server with the whole page embedded as HTML/JS (Lightweight Charts 4.2.3 + Plotly). |
| `coins.py` | Coin list and per-coin settings. Bucket size is decided once and saved in `data/coins.json`. Wall tiers: BTC fixed, others learned from order-book percentiles. |
| `fetch_candles.py` | Coinbase candles, with a **shared pacer per exchange** (Coinbase 6 requests/s; its real limit is about 10/s per IP). Retries keep download progress. Skips empty windows. A live refresh is one 1m request, and the forming candles of higher timeframes are built from 1m. Candle files are saved via temp file + swap (`save_parquet`, retries while Windows has the file open). |
| `record_orderbook.py` | Order-book bucketing, walls and hourly storage. |
| `open_interest.py` | Coinalyze data within a budget of 36/40 calls a minute (each symbol counts as 1). BTC: 8 markets plus 1-minute data. Others: top 4 stablecoin perps. 5m pulls happen 40s after each close. Series only count the markets tracked now (`_tracked`), so a delisted/replaced market can't blank the delta; a newly tracked market gets the full lookback once. |
| `strategy.py` | Shared engine: a Book (one account across all coins, 10× exposure cap, `max_open=4` in total), fees, slippage, after-cost reward:risk, and `Book.reject` reasons. |
| `project.py` + `rsi_timing.py` | **Project** (the owner's strategy): a reaction at a 15m+ level or imbalance, then a 5m close in the reversal direction, with the learned RSI turn and futures delta agreeing. Plus continuation after a ≥1× 1h-ATR correction. Targets are 1h+ levels at most 2R. Range mode uses a learned 50–90% factor. |
| `strategy_vwap.py` | **VWAP Reversion** bot. |
| `project_clones.py` | **The experiment:** four copies of Project (Project = control group, never changed for this), each with its own account file and one extra rule: **Smart Exits** (b4: re-scores RSI/1h-4h closes/delta each 5m close and moves stop/target or exits), **Breakeven** (b5: stop to breakeven at +0.75R), **Trendlines** (b6: needs a 1h/4h trendline bounce or breakout, caps targets at unbroken lines), **Floors/Ceilings** (b7: reaction must be at a 4h/daily level), plus **Learned Filter** (b8: Project's exact rules + `trade_brain.LearnedFilter`). Tuning blocks at the top. Managed stops only tighten; R is vs the risk at entry (`orig_stop`, `mgmt` log on the trade). |
| `journal.py` | Bot dashboard + trade journal (`/journal`): tabs Overview (compare table, verdicts, P&L chart), Side by side (each copy matched to Project trade by trade), How trades ended, Signals (what happened to every setup), Patterns (which conditions win, from `trade_memory.py`), Brain (`brain_tab()`: stage, memory growth, what it learned, honesty/calibration, what each kind of decision was worth, learning curve vs Project), Rules (settings version stamped on each trade), Bot detail, Trades. The maths is in `dashboard()` (tested); per-trade reasoning and excursions in after-cost R. Account files keep the newest 500 closed trades; older ones go to `*_archive.jsonl` and are read back on start. |
| `trade_memory.py` | **The bots' memory (watch only, never changes a trade).** Snapshot of each setup's numbers at decision time, closed candles only (`trade["features"]` on taken trades; tested for no look-ahead). Setups NOT taken (account full, cooldown, a copy's gate...) become **shadow trades**, followed on 1m candles with the same entry/stop/target/time limit (stop wins if one candle hits both): `<account>_shadows.jsonl` + `_shadows_open.json`. `journal.pattern_report` groups outcomes by condition; a verdict needs 30+ trades, a 99% range clear of 0 and the same sign in the older and newer half. Taken setups are followed the same plain way (`skip_kind="taken"`, left out of Patterns, used by the brain). **Decision log** (`DecisionLog`, `<account>_decisions.jsonl` + `_decisions_open.json`): every stop/target move, early exit and "hold" check (at +0.5R/+1R/-0.5R, brain bots) by any bot except Project, with the trade's state in R and a features snapshot (`SNAP_VER`); both paths (what it did vs not acting) are followed on 1m candles, `value` = R difference vs the risk at entry. Kinds: exit, hold, stop_to_be, stop_lock, stop_tighten, target_closer, target_further. |
| `trade_brain.py` | **A brain for every bot except Project** (`PaperBot(..., brain=True)`; Project = control, never gets one). Learns only from its own finished memory outcomes (exit before now). Lucky wins / unlucky losses count half. Entry: 50 most similar past setups (z-scored numbers + matching coin/setup/trend...); skips only if their avg R is below 0 at the top of the 99% range, or more proven-avoid than proven-take Patterns groups with negative avg. Exit: banks profit when, of 30+ similar setups that got this far, the stop share's 99% range sits above 50%. Acts only after 60 finished outcomes. Puts its target/stop/time odds on the trade (`trade["brain"]`), shown only in the trade review. Note: the copies now test their rule + a brain vs Project. **`LearnedFilter` (b8)** works harder: memory = its own + Project's and the copies' setups (read only, deduped); a weighted logistic model of "reaches target" trained on the older 70% and used only if it beats a plain guess by 3%+ (Brier) on the newer 30% (refit every 10 new outcomes); skips if the checked model expects a loss; placement grid (entry 0-0.4R better, stop 60-100%, target 60-100%) replayed on the 100 most similar setups from their best/worst points (unknown order -> the cautious outcome), used only if the gain's lower bound at z=3 is > 0 and it holds in both halves. A better entry waits up to `lf_wait_min` (30) min (`PaperBot.waiting`, not saved across restarts), cancelled if the stop is reached first (skip kind `unfilled`). It also manages its open trades from every bot's decision log (`decision_logs`, 100 nearest decisions finished before now): exits / moves only when that kind of decision has 30+ examples, a 99% lower bound > 0 and both halves positive; stops only tighten. It reads every Project-family bot's memory and decision log (b3-b7, never VWAP's). On every start `terminal.study_past` (background thread, waits for candles) gives **every brain** its own bot's past closed trades (`past_sources`; the Learned Filter: b3-b7 + its own, each setup once, skipping ones already in memory) via `trade_memory.PastTrades` (`<account>_history.jsonl`): original plan (`orig_stop`/`orig_target`) replayed on 1m, or 5m where 1m doesn't reach back; numbers re-worked from candles closed at that moment (or the trade's saved `features`). Each brain keeps a diary (`<account>_brain.json`: when patterns were learned/dropped, memory growth). |
| `data_check.py` | Runs every 30 min inside the terminal and on demand. Reads memory and disk only, sends **no requests**, and writes `data/data_check.json`. Run by hand (`python data_check.py`) it also opens the footer of every finished data file to find ones a crash damaged; `--repair` moves those to `data/damaged/` (5m book summaries are just deleted; the terminal rebuilds them). It never touches the order-book hour being recorded. |
| `backup_data.py` | Daily backup worker inside the terminal (first check 10 min after start) plus `python backup_data.py`. Zips `data/` without key files, copies to OneDrive (found via the `OneDrive` env var or `~/OneDrive*`), keeps 10 local / 7 cloud, writes `data/backup_status.json`. The fake world sets `BACKUP_CLOUD_DIR` to a sandbox folder. |
| `backtest.py` | Multi-coin shared-account backtest that writes `backtest_report.html`. |

Key behaviours to preserve:
- Bots judge each 5m candle only after it's final, with no look-ahead.
- A candle's futures delta only counts once a Coinalyze pull made 15s+ after the bar closed brought it in (`oi.settled_until`); Coinalyze also sends the still-forming bar, which must never be judged (`tests/test_delta_timing.py`).
- `evaluate()` and `diagnose()` run in one pass, so the checklist always matches the decision.
- Unrealized P&L includes exit costs.
- Switching coins re-fits the price axes.
- Charts already seen stay in the page's memory (per coin + timeframe, 30 min) and only newer candles are fetched (`/api/candles?since=`); half-downloaded history is never remembered. Futures panels are requested at the same time as the candles.
- The server speaks HTTP/1.1 keep-alive: every reply needs `Content-Length`, and Nagle is off (`disable_nagle_algorithm`), or each reply waits ~40ms.
- An empty chart loads in full as soon as candles exist.
- Project and its 4 copies share one set of candles + indicators per coin and 5m candle (`PaperBot.shared_context` -> `project.Context.from_shared`); each bot keeps its own settings, watches and extra rule. A copy's extra setup goes in `_extra()`, not `__init__`. Project's decisions must stay identical (`tests/test_review_fixes.py`).
- After the PC sleeps, `PaperBot.catch_up` replays the missed 1m candles through open trades before live-price exits resume.
- Keep the 2-second polls cheap (7 bots now): `oi.*_series` are memoized until new futures data arrives (`_stamp`), bots use `book_mid()` (no full book aggregation, 0.5s shared cache), `/api/bots?coin=&bot=` sends only the chart's coin and the open tab's checklist, and the page's timed refreshes use `poll()` so they never pile up. Per-trade details live in the journal, not the side panel.

## Tests
- `tests/run_all.py` runs the unit tests (about 500 checks). They use **generated practice candles** from `tests/_setup.py`, so they need no data or keys. This is what CI runs.
- `tests/ui/` holds browser tests against a fake world (fake exchanges plus fake Coinalyze). Run them by hand, as their README explains.
- When fixing a bug: reproduce it first (a fake-world flag or a planted fault), and prove the old code fails and the new code passes.

## Open ideas (only when the owner asks)
- **Phone view:** see the chart and open trades from a phone while away. View-only. Tailscale or Chrome Remote Desktop were suggested, plus a phone layout.
- **Avellaneda-Stoikov market maker:** reviewed, but needs data we don't collect (trade prints / L2 deltas, queue position).
