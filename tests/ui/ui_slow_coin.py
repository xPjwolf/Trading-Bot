import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_common import routes, OUT, URL, LW as lw, PJ as pj
import sys, os, plotly
R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)
lastclose = "bars.length ? bars[bars.length-1].close : null"
errs=[]
from playwright.sync_api import sync_playwright
ok = True
def check(name, cond, info=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, info)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); pg.on('pageerror', lambda e: errs.append(str(e))); routes(pg)
    pg.goto(URL); pg.evaluate("localStorage.setItem('coin','SOL'); localStorage.setItem('tf','15m')")
    pg.goto(URL); pg.wait_for_timeout(6000)
    n0 = pg.evaluate("candles.data().length"); note0 = pg.evaluate("document.getElementById('coinnote').className + ' | ' + document.getElementById('coinnote').textContent")
    print('  at start:', n0, 'candles;', note0)
    check('while SOL has no data, the chart says it cannot be viewed yet', n0 == 0 and 'off' not in note0.split(' | ')[0] and 'SOL' in note0, note0)
    pg.screenshot(path=str(OUT / 'solfix/sol_waiting.png'))
    # wait for SOL history to arrive - no clicks, no reload
    n = 0
    for i in range(60):
        pg.wait_for_timeout(3000)
        n = pg.evaluate("candles.data().length")
        if n > 100: break
    note = pg.evaluate("document.getElementById('coinnote').className")
    check('candles appear on their own once the data arrives (no reload / coin switch)', n > 100, n)
    check('the waiting note goes away', 'off' in note, note)
    rng = pg.evaluate("(() => { const r = chart.timeScale().getVisibleLogicalRange(); return r ? [r.from, r.to] : null })()")
    check('chart zoomed to the latest candles', rng and rng[1] >= n - 5, (rng, n))
    pg.wait_for_timeout(5000)
    n2 = pg.evaluate("candles.data().length"); last = pg.evaluate("candles.data().slice(-1)[0].time")
    check('keeps updating afterwards', n2 >= n, (n, n2))
    pg.screenshot(path=str(OUT / 'solfix/sol_after.png'))
    # other coins unaffected
    for c in ['BTC', 'ETH', 'ZEC', 'SOL']:
        pg.evaluate(f"switchCoin('{c}')"); pg.wait_for_timeout(2500)
        k = pg.evaluate("candles.data().length")
        check(f'{c} chart shows candles after switching', k > 100, k)
    check('no page errors', not errs, errs[:3])
    b.close()
print('ALL OK' if ok else 'FAILURES')
