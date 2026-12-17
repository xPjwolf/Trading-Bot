# Test entry-point inventory (Phase 7, PR B1)

Every Python file under `tests/` (recursive) and `dev/test_*.py`, each with its class. `tests/check_entrypoints.py`
(CI workflow step) and `tests/test_isolation.py` reconcile this table with the checkout: an unlisted file, a stale
row, or a file whose real first statements don't match its class fails CI. Stored as Markdown because the
repository hygiene allow-list permits only `.py` and `.md` under `tests/`.

Classes:
- **G**: guard via 'import _setup' (only allow-listed standard-library imports before it)
- **I**: 'import _isolation; _isolation.ensure_active()' is the first statement
- **U**: 'import _ui_blocked' is the first statement (UI tests off until PR B3)
- **R**: the runner (tests/run_all.py)
- **B**: the bootstrap (tests/_guard/bootstrap.py)
- **S**: support module; refuses a direct run
- **C**: CI check (tests/check_entrypoints.py); refuses being imported
- **D**: deferred to PR C

| File | Class | Note |
|---|---|---|
| dev/test_check_env.py | D | PR C |
| dev/test_check_repo_hygiene.py | D | PR C |
| tests/_guard/bootstrap.py | B |  |
| tests/_isolation.py | S |  |
| tests/_setup.py | S |  |
| tests/check_entrypoints.py | C |  |
| tests/run_all.py | R |  |
| tests/test_amd.py | G |  |
| tests/test_backup.py | G |  |
| tests/test_book_memory.py | G |  |
| tests/test_brain.py | G |  |
| tests/test_candle_gaps.py | G |  |
| tests/test_checklist.py | G |  |
| tests/test_clones.py | G |  |
| tests/test_collectors.py | G |  |
| tests/test_dashboard.py | G |  |
| tests/test_dashboard_live.py | G |  |
| tests/test_data_check.py | G |  |
| tests/test_decisions.py | G |  |
| tests/test_delta_timing.py | G |  |
| tests/test_desk.py | G |  |
| tests/test_desk_swaps.py | G |  |
| tests/test_efficiency.py | G |  |
| tests/test_fetch.py | G |  |
| tests/test_flip.py | G |  |
| tests/test_import_safety.py | I |  |
| tests/test_isolation.py | I |  |
| tests/test_journal.py | G |  |
| tests/test_learned.py | G |  |
| tests/test_live_guard.py | I |  |
| tests/test_macro_context.py | G |  |
| tests/test_maintenance.py | G |  |
| tests/test_memory.py | G |  |
| tests/test_multicoin.py | G |  |
| tests/test_openindex_checkup.py | G |  |
| tests/test_page_speed.py | G |  |
| tests/test_past.py | G |  |
| tests/test_phone.py | G |  |
| tests/test_preserve_check.py | G |  |
| tests/test_project.py | G |  |
| tests/test_reliability.py | G |  |
| tests/test_review_fixes.py | G |  |
| tests/test_rsi_timing.py | G |  |
| tests/test_speed.py | G |  |
| tests/test_strategy.py | G |  |
| tests/test_sync_openindex.py | G |  |
| tests/test_targets.py | G |  |
| tests/test_vwap.py | G |  |
| tests/test_weekly_review.py | G |  |
| tests/test_wick_exits.py | G |  |
| tests/ui/_ui_blocked.py | S |  |
| tests/ui/mock_coinalyze.py | U |  |
| tests/ui/run_fake.py | U |  |
| tests/ui/ui_backup.py | U |  |
| tests/ui/ui_bot_drawings.py | U |  |
| tests/ui/ui_bot_lines.py | U |  |
| tests/ui/ui_bot_panel.py | U |  |
| tests/ui/ui_bots.py | U |  |
| tests/ui/ui_brain.py | U |  |
| tests/ui/ui_common.py | U |  |
| tests/ui/ui_data_check.py | U |  |
| tests/ui/ui_patterns.py | U |  |
| tests/ui/ui_phone.py | U |  |
| tests/ui/ui_price_axis.py | U |  |
| tests/ui/ui_regress.py | U |  |
| tests/ui/ui_slow_coin.py | U |  |
| tests/ui/ui_switch_speed.py | U |  |
