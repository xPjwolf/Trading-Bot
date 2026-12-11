"""Phone view (view only) on a phone-sized screen: prices, chart, every bot's open trades; nothing can be changed.
Run with the fake world:  python tests/ui/run_fake.py &  then  python tests/ui/ui_phone.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
PURL = URL.replace("8765", "8766")
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_context(**p.devices['iPhone 13']).new_page(); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    posts = []; pg.on('request', lambda r: posts.append(r.url) if r.method != 'GET' else None)
    pg.goto(PURL); pg.wait_for_timeout(6000)
    check("phone page loads with the 'view only' badge", 'view only' in pg.inner_text('.top'))
    check("4 coin chips with prices", pg.locator('.coin').count() == 4 and '–' not in pg.inner_text('#coins').split('\n')[1], pg.inner_text('#coins')[:80])
    check("chart drew candles", pg.locator('#chart canvas').count() > 0 and not pg.is_visible('#chartmsg'))
    n_bots = pg.locator('.bot').count()
    check("a card for every bot", n_bots >= 8, n_bots)
    check("'updated' time shows", 'updated' in pg.inner_text('#upd'))
    # plant an open trade on ETH for the first bot (the fake world may have none open yet)
    pg.evaluate("""() => { const k = Object.keys(botsData)[0];
        botsData[k].open = [{coin:'ETH', setup:'REVERSAL', side:'short', entry_time: Date.now()-95*60000, entry: 3000, stop: 3030,
                             target: 2950, qty: 1, unrealized: 12.5, unrealized_r: 0.42, price: 2985}];
        renderBots(); drawLines(); }""")
    first = pg.locator('.bot').first
    t = first.inner_text()
    check("bot with an open trade is listed first, with coin/side/P&L", 'ETH' in t and 'SHORT' in t and '+$12.50' in t and '+0.42R' in t, t[:160])
    check("...entry/now/stop/target and how long it's been open", 'in 3,000' in t.replace('3000', '3,000') and 'stop' in t and 'target' in t and '1h 35m' in t, t)
    want = pg.evaluate("Object.values(botsData).reduce((s, b) => s + (b.open || []).length, 0)")
    check("open-trade summary at the top of the list", f'{want} open' in pg.inner_text('#opensum'), pg.inner_text('#opensum'))
    empty = pg.locator('.bot:not(:has(.tr))')
    check("bots without trades say so", empty.count() == 0 or all('No open trades' in empty.nth(i).inner_text() for i in range(empty.count())), empty.count())
    first.locator('.tr').click(); pg.wait_for_timeout(1500)
    check("tapping a trade switches the chart to its coin", pg.locator('.coin.on').inner_text().startswith('ETH'))
    check("...and draws its entry/stop/target lines", pg.evaluate("lines.length") == 3)
    pg.click('#tfs button[data-tf="1h"]'); pg.wait_for_timeout(1500)
    check("timeframe buttons work", pg.locator('#tfs button.on').inner_text() == '1h' and pg.evaluate("candleKey") == 'ETH|1h')
    w = pg.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
    check("fits the phone width (no sideways scrolling)", w[0] <= w[1], w)
    pg.screenshot(path=str(OUT / 'phone.png'), full_page=True)
    # full terminal through the phone link: loads, but its buttons can't change anything
    pg.goto(PURL + '/terminal'); pg.wait_for_timeout(6000)
    check("full terminal page opens on the phone link", pg.locator('#chart, canvas').count() > 0)
    r = pg.evaluate("fetch('/api/bot/toggle?id=b3', {method:'POST'}).then(r => r.status)")
    check("...a button action is refused (403)", r == 403, r)
    r = pg.evaluate("fetch('/api/backup/run').then(r => r.status)")
    check("...'back up now' is refused", r == 404, r)
    check("no page errors", not errs, errs[:3])
    b.close()
print(f"\n{sum(R)}/{len(R)} passed")
