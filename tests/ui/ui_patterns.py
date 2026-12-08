"""The dashboard's Patterns tab with real-looking data: which conditions win, from real trades plus what skipped
setups WOULD have done. Needs no fake world: the page is served from journal.py and fed a planted report.
    python tests/ui/ui_patterns.py"""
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
        shadows.append(dict(x, time=T0 + k * H, skip_kind="max_open"))
    else:
        closed.append(dict(x, entry_time=T0 + k * H, signal_time=T0 + k * H, exit_time=T0 + k * H + H, pnl=r * 100, qty=1,
                           entry=1, stop=1, target=1, why="target" if win else "stop", fees=0))
bots = [dict(key="b3", name="Project", start=10_000, equity=10_000, closed=closed, open=[], cfg=P.CONFIG, shadows=shadows,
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
    txt = pg.inner_text('#sections').replace('TAKE MORE LIKE THESE', 'Take more like these').replace('AVOID THESE', 'Avoid these')
    check("Patterns tab opens with a bot picker", pg.locator('#bsel').is_visible() and 'Patterns' in txt)
    check("shows real trades + skipped setups followed to the end, and how many are still followed",
          '120 real trades + 120 skipped setups' in txt and '3 still being followed' in txt, txt[:300])
    check("'Take more like these' names the winning condition", 'Take more like these' in txt and 'with' in txt.split('Take more like these')[1][:200])
    check("'Avoid these' names the losing condition", 'against' in txt.split('Avoid these')[1][:200], txt.split('Avoid these')[1][:200])
    check("each condition has its own table with a verdict", pg.locator('#sections .card').count() >= 5 and 'wins beyond luck' in txt and 'loses beyond luck' in txt)
    check("explains the luck guard in plain words", 'lucky spell' in txt and '99%' in txt)
    pg.screenshot(path=str(OUT / 'dash_patterns.png'), full_page=True)
    pg.click('#bsel button[data-k="b2"]'); pg.wait_for_timeout(500)
    check("a bot with nothing yet says so plainly", 'Nothing yet' in pg.inner_text('#sections'))
    pg.click('#bsel button[data-k="b3"]'); pg.set_viewport_size({'width': 390, 'height': 844}); pg.wait_for_timeout(600)
    check("fits a phone screen (no sideways page scroll)", pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"),
          pg.evaluate("document.documentElement.scrollWidth"))
    pg.screenshot(path=str(OUT / 'dash_patterns_phone.png'), full_page=True)
    check("no page errors", not errs, errs[:3])
print(f"\n{sum(R)}/{len(R)} passed")
