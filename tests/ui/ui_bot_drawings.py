"""Each bot tab shows only its own chart drawings: Trendlines -> trendlines, Floors/Ceilings -> floors and ceilings,
AMD -> its ranges and stop hunts, every other bot -> none.
Run with the fake world:  python tests/ui/run_fake.py &   then   python tests/ui/ui_bot_drawings.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
AMD = """(() => {                            // the fake world rarely has an AMD setup going - plant one
  const c = bars[bars.length - 1].close;
  botsData.b9.coins[coin].drawings = { candle: 0, items: [
    { type: 'level', price: c * 1.004, role: 'amd', label: 'AMD long range high' },
    { type: 'level', price: c * 0.996, role: 'amd', label: 'AMD long range low' },
    { type: 'level', price: c * 0.993, role: 'amd_hunt', label: 'AMD long stop hunt' }] };
  shapeKey = ''; drawBotShapes();
})()"""
SHAPES = "shapeSeries.map(s => s.options().title)"
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.wait_for_timeout(7000)
    pg.click('#tfbar button[data-tf="15m"]'); pg.wait_for_timeout(2500)
    def tab(k):
        pg.click(f'#bottabs button[data-b="{k}"]'); pg.wait_for_timeout(2800); return pg.evaluate(SHAPES)
    t = tab('b6')
    check("Trendlines tab: trendlines drawn", len(t) > 0 and all(('resistance' in x or 'support' in x) for x in t), t)
    check("Trendlines tab: no floors/ceilings", not any(('floor' in x or 'ceiling' in x) for x in t))
    t = tab('b7')
    check("Floors/Ceilings tab: floors and ceilings drawn", len(t) > 0 and all(('floor' in x or 'ceiling' in x) for x in t), t)
    check("Floors/Ceilings tab: no trendlines", not any(('resistance' in x or 'support' in x) for x in t))
    lv = pg.evaluate("""(() => { const c = bars[bars.length-1].close, lo = candles.priceScale(), r = chart.priceScale('right');
        const ys = shapeSeries.map(s => [s.options().title, s.data()[0].value]);
        const below = ys.filter(y => y[1] <= c).sort((a, b) => b[1] - a[1])[0], above = ys.filter(y => y[1] > c).sort((a, b) => a[1] - b[1])[0];
        return [below, above].filter(Boolean).map(y => [y[0], candles.priceToCoordinate(y[1])]); })()""")
    check("Floors/Ceilings tab: nearest floor and ceiling are on screen", lv and all(y is not None and 0 <= y <= 2000 for _, y in lv), lv)
    pg.screenshot(path=str(OUT / 'bot_floors.png'))
    pg.click('#bottabs button[data-b="b9"]'); pg.wait_for_timeout(300)
    pg.route('**/api/bots*', lambda r: r.abort()); pg.wait_for_timeout(2200)
    pg.evaluate(AMD); t = pg.evaluate(SHAPES)
    check("AMD tab: only its range and stop hunt", sorted(t) == sorted(['AMD long range high', 'AMD long range low', 'AMD long stop hunt']), t)
    pg.unroute('**/api/bots*')
    for k in ('b3', 'b4', 'b5', 'b8', 'b2'):
        t = tab(k)
        check(f"tab {k}: no bot drawings", t == [], t)
    tab('b6')
    pg.evaluate("setPanel('drawings', false)")
    check("Panels switch off hides the open tab's lines", pg.evaluate(SHAPES) == [])
    pg.evaluate("setPanel('drawings', true)")
    check("switch back on shows them again", len(pg.evaluate(SHAPES)) > 0)
    pg.click('#tfbar button[data-tf="1h"]'); pg.wait_for_timeout(2500)
    check("timeframe switch keeps the tab's lines", len(pg.evaluate(SHAPES)) > 0)
    pg.screenshot(path=str(OUT / 'bot_trendlines.png'))
    check("no page errors", not errs, errs)
    b.close()
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
