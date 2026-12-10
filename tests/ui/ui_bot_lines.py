"""Chart shows trade arrows and entry/stop/target lines only for the bot whose tab is open.
Run with the fake world:  python tests/ui/run_fake.py &   then   python tests/ui/ui_bot_lines.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
PLANT = """(() => {
  const px = bars[bars.length - 1].close, t = bars[bars.length - 5].time * 1000;
  const trade = (stop, target) => ({ coin, setup: 'REVERSAL', side: 'long', entry: px, stop, target, entry_time: t,
                                     qty: 1, unrealized: 0, unrealized_r: 0, price: px });
  const done = (k, tag) => ({ coin, setup: 'REVERSAL', side: 'short', entry: px, stop: px * 1.01, target: px * 0.98,
                              entry_time: bars[bars.length - 40].time * 1000, exit_time: bars[bars.length - 30].time * 1000, pnl: 10, r: 1 });
  for (const k of ['b2', 'b3', 'b4', 'b5', 'b6', 'b7', 'b8', 'b9']) { botsData[k].closed = [done()]; botsData[k].open = []; }
  botsData.b3.open = [trade(px * 0.99, px * 1.02)];                // Project
  botsData.b4.open = [trade(px * 0.995, px * 1.01)];               // Smart Exits moved its stop and target
  botsData.b5.open = [trade(px, px * 1.02)];                       // Breakeven
  drawBotOnChart();
})()"""
TITLES = "botLines.map(l => l.options().title)"
MARKS = "candles.markers().map(m => m.text.split(' ')[0])"
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.wait_for_timeout(7000)
    pg.route('**/api/bots*', lambda r: r.abort())                  # keep the planted trades from being replaced
    pg.click('#bottabs button[data-b="b3"]'); pg.wait_for_timeout(300)
    pg.evaluate(PLANT); t = pg.evaluate(TITLES)
    check("Project tab: only Project's entry/stop/target lines", len(t) == 3 and all(x.startswith('PRJ') for x in t), t)
    check("Project tab: arrows are only Project's (past + open trades)", pg.evaluate(MARKS) == ['PRJ'] * 3, pg.evaluate(MARKS))
    stop = [l for l in pg.evaluate("botLines.map(l => [l.options().title, l.options().price])") if 'stop' in l[0]]
    pg.click('#bottabs button[data-b="b4"]'); pg.wait_for_timeout(300); pg.evaluate(PLANT)
    t = pg.evaluate(TITLES)
    check("Smart Exits tab: only Smart Exits' lines", len(t) == 3 and all(x.startswith('SMART') for x in t), t)
    check("Smart Exits tab: arrows are only Smart Exits' (copies' arrows used to start hidden)", pg.evaluate(MARKS) == ['SMART'] * 3, pg.evaluate(MARKS))
    stop2 = [l for l in pg.evaluate("botLines.map(l => [l.options().title, l.options().price])") if 'stop' in l[0]]
    check("Smart Exits' line shows its own moved stop", stop and stop2 and stop2[0][1] > stop[0][1], (stop, stop2))
    pg.click('#bottabs button[data-b="b5"]'); pg.wait_for_timeout(300)
    t = pg.evaluate(TITLES)
    check("switching tab redraws at once (Breakeven)", len(t) == 3 and all(x.startswith('BE') for x in t), t)
    pg.click('#bottabs button[data-b="b2"]'); pg.wait_for_timeout(300)
    check("VWAP tab with no open trade: no lines", pg.evaluate(TITLES) == [], pg.evaluate(TITLES))
    check("VWAP tab: only its past trade's 2 arrows", pg.evaluate(MARKS) == ['VWAP'] * 2, pg.evaluate(MARKS))
    pg.evaluate("setPanel('trades', false)")
    check("Panels switch 'Open bot tab's trades' off hides arrows and lines", pg.evaluate(MARKS) == [] and pg.evaluate(TITLES) == [])
    pg.evaluate("setPanel('trades', true)")
    pg.click('#bottabs button[data-b="b4"]'); pg.wait_for_timeout(300)
    pg.screenshot(path=str(OUT / 'bot_lines.png'))
    check("no page errors", not errs, errs)
    b.close()
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
