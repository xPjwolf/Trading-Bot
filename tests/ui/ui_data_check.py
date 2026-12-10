import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_common import routes, OUT, URL, LW as lw, PJ as pj
import sys, os, plotly
from playwright.sync_api import sync_playwright
ok = True
def chk(n, c, i=''):
    global ok; ok &= bool(c); print(('PASS ' if c else 'FAIL ') + n, i)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.wait_for_timeout(5000)
    st = pg.inner_text('#stxt')
    chk('live dot shows the data issue count', 'data issue' in st, st)
    chk('live dot text turns yellow for warnings', pg.evaluate("document.getElementById('status').classList.contains('dcwarn')"))
    pg.click('#status'); pg.wait_for_timeout(1500)
    box = pg.inner_text('#dcbox')
    chk('health panel has the Data check section', 'Data check' in box and 'warning' in box and 'next' in box, box[:160])
    chk('issues listed with coin and area', pg.locator('#dcbox .dci.warn').count() >= 1)
    pg.screenshot(path=str(OUT / 'solfix/dc_panel.png'))
    pg.wait_for_timeout(62000)
    pg.wait_for_timeout(3500)
    before = pg.evaluate("fetch('/api/health').then(r => r.json()).then(h => h.datacheck.report.at)")
    chk('"check now" enabled again after a minute', not pg.evaluate("document.getElementById('dcrun').disabled"))
    pg.click('#dcrun'); pg.wait_for_timeout(6000)
    after = pg.evaluate("fetch('/api/health').then(r => r.json()).then(h => h.datacheck.report.at)")
    chk('"check now" runs a new check', after > before, (before, after))
    chk('panel stays open after clicking it', pg.evaluate("document.getElementById('healthdd').classList.contains('open')"))
    chk('no page errors', not errs, errs[:2])
    b.close()
print('ALL OK' if ok else 'FAILURES')
