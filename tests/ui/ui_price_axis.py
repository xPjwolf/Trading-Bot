import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_common import routes, OUT, URL, LW as lw, PJ as pj
import sys, os, plotly
from playwright.sync_api import sync_playwright
ok = True
def chk(name, cond, info=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, info)
VIS = """(() => { const el = document.getElementById('chart'), h = el.clientHeight;
  const top = candles.coordinateToPrice(10), bot = candles.coordinateToPrice(h - 30);
  const last = bars.length ? bars[bars.length - 1].close : null; return [bot, top, last]; })()"""
def inview(v): return v[2] is not None and v[0] <= v[2] <= v[1]
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.evaluate("localStorage.setItem('coin','SOL')"); pg.goto(URL); pg.wait_for_timeout(6000)
    box = pg.evaluate("(() => { const r = document.getElementById('chart').getBoundingClientRect(); return [r.right, r.top, r.height] })()")
    x = box[0] - 40; y = box[1] + box[2] * 0.4
    for path in ['drag price axis', 'scroll-zoom price axis', 'no touching']:
        pg.evaluate("switchCoin('SOL')"); pg.wait_for_timeout(2500)
        if path == 'drag price axis':
            pg.mouse.move(x, y); pg.mouse.down(); pg.mouse.move(x, y + 160, steps=8); pg.mouse.up()
            # and drag the chart itself up/down
            pg.mouse.move(box[0] - 400, y); pg.mouse.down(); pg.mouse.move(box[0] - 400, y + 120, steps=8); pg.mouse.up()
        elif path == 'scroll-zoom price axis':
            pg.mouse.move(x, y); pg.mouse.wheel(0, -600)
        pg.wait_for_timeout(500)
        for c in ['BTC', 'ETH', 'ZEC', 'SOL', 'BTC']:
            pg.evaluate(f"switchCoin('{c}')"); pg.wait_for_timeout(2500)
            v = pg.evaluate(VIS)
            chk(f'{path}: after switching to {c}, its price is on screen', inview(v), [round(t, 2) for t in v if t is not None])
    # timeframe change after dragging
    pg.mouse.move(x, y); pg.mouse.down(); pg.mouse.move(x, y + 200, steps=8); pg.mouse.up()
    pg.mouse.move(box[0] - 400, y); pg.mouse.down(); pg.mouse.move(box[0] - 400, y - 300, steps=8); pg.mouse.up()
    pg.click('#tfbar button[data-tf="1h"]'); pg.wait_for_timeout(2500)
    chk('after dragging then changing timeframe, price is on screen', inview(pg.evaluate(VIS)))
    chk('no page errors', not errs, errs[:2])
    pg.screenshot(path=str(OUT / 'solfix/scale_after.png'))
    b.close()
print('ALL OK' if ok else 'FAILURES')
