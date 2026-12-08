"""Bot panel + journal after the speed-up: every tab works, the panel stays slim, switching is quick.
Run with the fake world:  python tests/ui/run_fake.py &   then   python tests/ui/ui_bots.py"""
import json, time, urllib.request
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
raw = urllib.request.urlopen(URL + "/api/bots?bot=b3&coin=BTC").read()
d = json.loads(raw)
check("bot feed has all 6 bots", set(d) == {"b2", "b3", "b4", "b5", "b6", "b7"}, sorted(d))
check("bot feed is small (< 40 KB)", len(raw) < 40_000, f"{len(raw) // 1000} KB")
check("only the open tab carries its checklist", "checklist" in d["b3"]["coins"]["BTC"] and "checklist" not in d["b4"]["coins"]["BTC"])
check("only the chart's coin is sent", list(d["b3"]["coins"]) == ["BTC"])
t = time.time(); [urllib.request.urlopen(URL + "/api/bots?bot=b3&coin=BTC").read() for _ in range(10)]
check("bot feed answers quickly (avg < 60 ms)", (time.time() - t) / 10 < 0.06, f"{(time.time() - t) * 100:.0f} ms")
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.wait_for_timeout(7000)
    for k, name in (("b4", "Smart Exits"), ("b5", "Breakeven"), ("b6", "Trendlines"), ("b7", "Floors/Ceilings"), ("b2", "VWAP"), ("b3", "Reversal")):
        pg.click(f'#bottabs button[data-b="{k}"]'); pg.wait_for_timeout(2600)
        txt = pg.inner_text('#botsec')
        check(f"tab {k}: shows {name} with its checklist", name in pg.inner_text('#botstrat') and ('Looking for a trade' in txt or 'LOOKING' in txt.upper())
              and 'loading...' not in pg.inner_text('#botcheck'), pg.inner_text('#botstrat'))
    check("panel has no per-trade 'recent trades' list any more (it's in the journal)", pg.locator('#botlog').count() == 0)
    check("panel links to the journal", pg.locator('#botsec a[href="/journal"]').count() == 1)
    check("activity shows at most 8 lines", pg.locator('#botact .act').count() <= 8)
    pg.evaluate("switchCoin('ETH')"); pg.wait_for_timeout(2600)
    check("coin switch: panel follows the coin", 'ETH' in pg.inner_text('#botchk_when'), pg.inner_text('#botchk_when'))
    for tf in ['1h', '15m', '5m']:
        t0 = time.time(); pg.click(f'#tfbar button[data-tf="{tf}"]')
        pg.wait_for_function(f"bars.length > 10 && (bars[1].time - bars[0].time) === {dict(m1=60, m5=300, m15=900, h1=3600)['m' + tf[:-1] if tf.endswith('m') else 'h1']}", timeout=10000)
        check(f"tf {tf}: chart reloads quickly (< 2s)", time.time() - t0 < 2, f"{time.time() - t0:.2f}s")
    pg.evaluate("switchCoin('BTC')"); pg.wait_for_timeout(2600)
    pg.click('#bottabs button[data-b="b6"]'); pg.wait_for_timeout(2600)
    check("trendlines drawn on the chart", pg.evaluate("shapeSeries.length") > 0, pg.evaluate("shapeSeries.length"))
    pg.screenshot(path=str(OUT / 'bots_panel.png'))
    pg.goto(URL + '/journal'); pg.wait_for_timeout(3500)
    body = pg.inner_text('body')
    check("journal: bot comparison table on the All bots tab", 'Compare bots' in body and pg.locator('tr.cmp').count() == 6, pg.locator('tr.cmp').count())
    pg.locator('tr.cmp').nth(2).click(); pg.wait_for_timeout(800)
    check("journal: a bot's tab shows its activity log", 'Activity' in pg.inner_text('#sections'))
    pg.screenshot(path=str(OUT / 'journal_compare.png'))
    check("no page errors", not errs, errs[:3])
print(f"\n{sum(R)}/{len(R)} passed")
