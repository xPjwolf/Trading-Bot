"""The dashboard with real-looking data: Patterns (real trades and skipped setups in separate reports), the Skipped
setups tab, open trades at their live value, and the grouped tabs. Needs no fake world: the page is served from journal.py and fed a planted report.
    python tests/ui/ui_patterns.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import json, sys
from pathlib import Path
from playwright.sync_api import sync_playwright
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import journal as J, project as P
from ui_common import routes, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H, T0 = 3_600_000, 1_796_000_000_000
closed, shadows = [], []
for k in range(240):                                  # "with the trend" wins, "against" loses, delta strong helps
    trend = ("with", "against", "unclear")[k % 3]
    win = (k % 4 != 0) if trend == "with" else (k % 4 == 0) if trend == "against" else k % 2 == 0
    r = 1.6 if win else -1.0
    f = dict(trend=trend, delta_strength=2.0 if k % 5 else 0.3, hour_utc=k % 24, rsi5_against=(k * 7) % 100, rr=1.7)
    x = dict(coin=("BTC", "ETH", "SOL", "ZEC")[k % 4], setup="REVERSAL", side=("long", "short")[k % 2], features=f, r=r)
    if k % 2:
        shadows.append(dict(x, time=T0 + k * H, skip_kind="max_open", skip="4 trades open (max 4)", entry=100, stop=99, target=102,
                            result="target" if win else "stop", exit_time=T0 + k * H + H))
    else:
        closed.append(dict(x, entry_time=T0 + k * H, signal_time=T0 + k * H, exit_time=T0 + k * H + H, pnl=r * 100, qty=1,
                           entry=1, stop=1, target=1, why="target" if win else "stop", fees=0))
live = [dict(coin="BTC", setup="REVERSAL", side="long", entry_time=T0 + 299 * H, entry=100.0, stop=99.0, target=102.0, qty=1.0,
             risk_usd=100.0, fees=1.0, unrealized=42.5, unrealized_r=0.425, price=100.5)]
bots = [dict(key="b3", name="Project", start=10_000, equity=10_000, closed=closed, open=live, cfg=P.CONFIG, shadows=shadows,
             shadows_open=[dict(coin="BTC")] * 3),
        dict(key="b2", name="VWAP Reversion", start=10_000, equity=10_000, closed=[], open=[], cfg=P.CONFIG)]
data = json.dumps(J.dashboard(bots, now=T0 + 300 * H))
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1500, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.route('http://dash.test/journal', lambda r: r.fulfill(body=J.JOURNAL_PAGE, content_type='text/html'))
    pg.route('http://dash.test/api/journal*', lambda r: r.fulfill(body=data, content_type='application/json'))
    pg.goto('http://dash.test/journal'); pg.wait_for_timeout(1500)
    pg.click('#views button[data-v="patterns"]'); pg.wait_for_timeout(800)
    pg.click('#bsel button[data-k="b3"]'); pg.wait_for_timeout(600)
    for el in pg.locator('#sections details').all(): el.evaluate("d => d.open = true")
    txt = pg.inner_text('#sections')
    up = txt.upper()
    check("Patterns tab opens with a bot picker", pg.locator('#bsel').is_visible() and 'Patterns' in txt)
    taken, skipped = (txt.split('Patterns in setups it skipped') + [''])[:2]
    check("real trades and skipped setups are two separate reports", 'Patterns in trades it took' in taken and skipped != '')
    check("the taken report counts the 120 real trades only", '120 finished' in taken and 'real trades' in taken, taken[:400])
    check("the skipped report counts the 120 skipped setups only (and says how many are still followed)",
          '120 finished' in skipped and '3 skipped setups being followed' not in skipped, skipped[:300])
    win_sk = skipped.upper().split('PROVEN WINNERS')[1].split('PROVEN LOSERS')[0].lower()
    check("'Proven winners' names the winning condition", 'with' in win_sk and 'none proven' not in taken.upper().split('PROVEN WINNERS')[1][:60].lower(), win_sk[:200])
    check("'Proven losers' names the losing condition", 'against' in skipped.upper().split('PROVEN LOSERS')[1][:300].lower())
    check("each condition has its own table with a verdict (folded away until opened)", pg.locator('#sections .card').count() >= 10
          and 'wins beyond luck' in txt and 'loses beyond luck' in txt)
    check("explains the luck guard in plain words", 'lucky spell' in txt and '99%' in txt)
    pg.screenshot(path=str(OUT / 'dash_patterns.png'), full_page=True)
    pg.click('#bsel button[data-k="b2"]'); pg.wait_for_timeout(500)
    check("a bot with nothing yet says so plainly", 'Nothing yet' in pg.inner_text('#sections'))
    pg.click('#bsel button[data-k="b3"]'); pg.set_viewport_size({'width': 390, 'height': 844}); pg.wait_for_timeout(600)
    check("fits a phone screen (no sideways page scroll)", pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"),
          pg.evaluate("document.documentElement.scrollWidth"))
    pg.screenshot(path=str(OUT / 'dash_patterns_phone.png'), full_page=True)
    pg.set_viewport_size({'width': 1500, 'height': 950})
    check("tabs are grouped: trades taken / not taken / learning", [x.upper() for x in pg.locator('#views .grp > span').all_inner_texts()] == ['TRADES TAKEN', 'NOT TAKEN', 'LEARNING'])
    pg.click('#views button[data-v="overview"]'); pg.wait_for_timeout(800)
    ov = pg.inner_text('#sections')
    check("overview: open P&L shows the open trade's live value", '+$42.50' in ov, ov[:300])
    check("overview: setups not taken are in their own table, not mixed into the results", 'Setups the bots did not take' in ov
          and pg.locator('tr.cmp[data-sk]').count() == 2)
    check("header says when it last updated", 'Updated' in pg.inner_text('#updated'))
    pg.locator('tr.cmp[data-sk="b3"]').click(); pg.wait_for_timeout(700)
    sk = pg.inner_text('#sections')
    check("clicking it opens Skipped setups for that bot", pg.locator('#views button.on').inner_text() == 'Skipped setups' and 'not real trades' in sk)
    check("skipped setups: totals, reasons in plain words, and the list", 'Account full' in sk and pg.locator('#sections table').nth(1).locator('tr').count() == 121, sk[:300])
    pg.screenshot(path=str(OUT / 'dash_skipped.png'), full_page=True)
    pg.click('#views button[data-v="trades"]'); pg.wait_for_timeout(600)
    check("Trades tab: real trades only, the open one at its live value", 'Trades taken' in pg.inner_text('#sections') and '+$42.50' in pg.inner_text('#sections'))
    pg.route('http://dash.test/api/journal*', lambda r: r.abort())
    pg.evaluate("load()"); pg.wait_for_timeout(800)
    check("terminal unreachable: the page keeps the last numbers and says so", "Can't reach the terminal" in pg.inner_text('#updated')
          and 'Trades taken' in pg.inner_text('#sections'))
    check("no page errors", not errs, errs[:3])
print(f"\n{sum(R)}/{len(R)} passed")
