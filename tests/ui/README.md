# Browser tests (run by hand - not on GitHub)

**Switched off until PR B3 (Phase 7).** Every file here imports `_ui_blocked.py` as its first statement, so running
any of them stops at once (exit 2) with "Browser/UI tests are switched off until PR B3". The notes below describe how
they worked and will apply again once B3 switches them back on inside the test guard.

These drive the real terminal page in a headless browser against a **fake world**: fake exchanges and a fake
Coinalyze, so no internet, keys or real data are needed. `run_fake.py` copies the code into a throwaway folder
(default `/tmp/trading_fake_world`), so your real `data/` folder is never touched.

Needs: `pip install playwright && playwright install chromium`, plus Node's `npm` (to fetch the chart library once).

    python tests/ui/run_fake.py &            # start the fake world, wait ~2-3 minutes for history to load
    python tests/ui/ui_regress.py            # 57 checks: API, chart, panels, bots, journal
    python tests/ui/ui_price_axis.py         # price axis re-fits on coin/timeframe switch
    python tests/ui/ui_data_check.py         # data-check panel, live-dot badge, "check now"
    python tests/ui/ui_backup.py             # daily backup: zip + fake-OneDrive copy, no key inside, "back up now"
    python tests/ui/ui_bots.py               # bot tabs (Project + its copies), slim panel, quick switching, every dashboard tab, phone width
    python tests/ui/ui_bot_lines.py          # trade arrows + entry/stop/target lines show only for the bot whose tab is open
    python tests/ui/ui_bot_drawings.py       # each bot tab shows only its own drawings (trendlines / floors / AMD)
    python tests/ui/ui_bot_panel.py          # range symbol + the closed "Looking for a trade" drop-down (one strategy at a time)
    python tests/ui/ui_phone.py              # phone view (port 8766) on an iPhone-sized screen: open trades per bot, chart, nothing can be changed
    python tests/ui/ui_patterns.py           # Patterns tab with planted data (needs no fake world)
    python tests/ui/ui_brain.py              # brain status on Bot detail, its odds in a trade review, the Brain tab (needs no fake world)
    python tests/ui/ui_switch_speed.py       # seen charts come back from memory, futures load with candles, connections reused

    python tests/ui/run_fake.py --slow-sol & # SOL history arrives late (first-run download)
    python tests/ui/ui_slow_coin.py          # chart fills in by itself, "can't be viewed yet" message

    python tests/ui/run_fake.py --coinbase-limit   # fake Coinbase enforcing 10 requests/s (rate-limit pacing)

Screenshots go to `<sandbox>/screens/`.
