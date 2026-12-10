# Crypto Terminal

A live trading terminal for **BTC, ETH, SOL and ZEC**, running locally in your browser.

- Charts with RSI, futures delta, open interest, funding and liquidations.
- Order books combined from Coinbase, Kraken, Bitstamp and Gemini, with a liquidity heatmap.
- **Paper-trading** bots: **VWAP Reversion**, **Project**, and four test copies of Project (Smart Exits, Breakeven,
  Trendlines, Floors/Ceilings), each with one extra rule. Every bot has its own $10,000 fake-money account that trades all coins.
- A trade journal, and a backtester.

> Paper trading only. No real orders are placed, and no exchange login is needed.

## Files

| File | What it does |
|---|---|
| `terminal.py` | **Start here.** Runs the terminal: data collection, bots, and the web page at http://localhost:8765 |
| `coins.py` | The coin list and per-coin settings (price steps, order-book sizes) |
| `fetch_candles.py` | Downloads and updates candles, and paces requests so exchanges don't block you |
| `record_orderbook.py` | Records order-book snapshots for each exchange |
| `open_interest.py` | Futures data from Coinalyze: open interest, funding, liquidations, buy/sell volume |
| `strategy.py` | Shared bot engine: the paper account, fees, slippage, stops and targets |
| `project.py` | The **Project** strategy: reversals and continuations at 15m+ levels and imbalances |
| `rsi_timing.py` | Project's learned RSI-turn timing and range detection |
| `project_clones.py` | The four Project copies for the experiment (Project itself is the control group). All their settings are at the top |
| `strategy_vwap.py` | The **VWAP Reversion** strategy |
| `journal.py` | The trade journal page: every trade's reasoning, entry/exit and what went right or wrong |
| `trade_memory.py` | The bots' memory: each setup's numbers, plus what skipped setups would have done (the dashboard's Patterns tab) |
| `backtest.py` | Tests the strategies on saved history and writes `backtest_report.html` |
| `data_check.py` | Checks the data the bots trade on, every 30 min inside the terminal (or run it yourself) |
| `backup_data.py` | Backs up your `data/` folder to OneDrive once a day (inside the terminal), copying only new or changed files |
| `tests/` | Automatic checks of the bots and data handling, run by GitHub on every update (`python tests/run_all.py` runs them yourself) |

## Setup (once per computer)

1. Install Python 3.11 or newer from python.org, and tick **"Add Python to PATH"** during install.
2. In this folder, run:
   ```
   python -m pip install -r requirements.txt
   ```
3. **Coinalyze key (for the futures data).** Create a file named `coinalyze_key.txt` in this folder and paste only your key into it.
   - It is listed in `.gitignore`, so it never goes to GitHub.
   - Don't paste it into chats or share it.
4. Run:
   ```
   python terminal.py
   ```
   The browser opens by itself. New coins take a few minutes to download the first time.

## What is NOT on GitHub (and why)

`.gitignore` keeps these files on your computer only:

- `coinalyze_key.txt` and any other key or secret files. **Never upload these, even to a private repo.**
- `data/`: candles, order books, futures data, and your paper accounts and journal. It's too big and grows daily, so it's backed up to OneDrive instead (see below).
- `backups/`, which holds the backup when OneDrive isn't set up (and any old backup zips).
- Generated files (`chart.html`, `backtest_report.html`, `backtest_trades.csv`) and Python cache files.
- Windows duplicate downloads, like `fetch_candles (2).py`.

If you ever use exchange API keys, never turn on **withdrawals** for them.

## Backing up your data

**Automatic:** while the terminal runs, it backs up `data/` to **OneDrive, in a folder called `Trading-Bot backups`**, once a day
(first check ~10 minutes after start):
- `Trading-Bot backups/data` is an exact copy of your `data/` folder as of the last backup.
- Only new or changed files are copied. A finished hour of order books never changes, so it's copied once and never again.
  The backup stays about the size of your data instead of piling up copies.
- `Trading-Bot backups/history/<date>` keeps the previous version of any file that changed or disappeared, for 7 days.
- If your `data/` folder ever looks emptied out, the backup refuses to touch the copy and says so.
- The panel warns you when the backup gets near the 5 GB of a free OneDrive.

OneDrive is found by itself once the OneDrive app is signed in on this PC. Until then the same backup goes to `backups/` in this folder.
Key files (`coinalyze_key.txt` and the like) are never copied.

Click the live dot at the top to see the last backup, or press **back up now**. You can also run it yourself:
```
python backup_data.py
```

**To restore:** close the terminal, then copy `Trading-Bot backups/data` back into this folder. For an older copy of one file, look in `history/`.

Backup zips from before this change (`data-*.zip`) are left where they are; delete them whenever you like.

## Data check

Inside the terminal, the data the bots trade on is checked every 30 minutes (first check ~3 minutes after start).
It only reads what the terminal already has - **no extra exchange or Coinalyze requests** - and writes one small
report, `data/data_check.json`, overwritten each time.

It looks for: missing, duplicate, out-of-order or impossible candles; candles that stopped updating; timeframes that
disagree with each other; one exchange's price drifting from the others; order books that stopped; 5m candles with
no futures delta (Project skips those); and open trades whose stop or target was passed without closing.

The live dot shows "· N data issues" when something needs a look - click it for the details, or **check now** to
re-run (at most once a minute). `python data_check.py` checks your saved files without the terminal running.

## Automatic tests

Every time code is pushed, GitHub runs the tests in `tests/` (see the **Actions** tab on the repo).
They check that the bots never use an unfinished candle, the checklist matches the bot's decision, fees and slippage
are counted, every coin's prices are handled the same way, and the downloader survives gaps.
A green check next to a commit means everything passed; a red X means that update broke something - don't run it.
The tests use generated practice candles, so they don't need your data or your key.

## Updating the code

There are two copies of the code on the PC, and they are never mixed:

- **Live** (`Downloads\cmd`): runs your terminal and holds your data. Nobody edits code here.
- **Development** (`Documents\GitHub\Trading-Bot`): where every change is made and tested.

How a change gets made:

1. It is made on its own branch in the development copy and sent to GitHub as a **pull request** (a change waiting for your OK).
2. GitHub runs the tests (green check / red X), and another AI reviews it.
3. You decide whether to merge it. Nothing is ever pushed straight to `main`.
4. Your live terminal only changes when you approve a deployment of that exact version. See [docs/DEPLOY.md](docs/DEPLOY.md). Deployments are paused until their safety checks are built and audited.

To undo a merged change: on GitHub, open the pull request and click **Revert** (that makes a new pull request for you to approve). Undoing a deployment uses the backup each deployment makes (docs/DEPLOY.md). Your trading data and learning memory are never restored automatically: that always needs your separate OK.
