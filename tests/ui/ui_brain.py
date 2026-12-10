"""The brain on the dashboard: Bot detail says whether each bot's brain is learning or on (Project: no brain), and a
trade's review shows the brain's odds of target / stop at entry. Needs no fake world.
    python tests/ui/ui_brain.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import json, sys
from pathlib import Path
from playwright.sync_api import sync_playwright
sys.path.insert(0, str(Path(__file__).resolve().parents[2])); sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _setup, journal as J, project as P, terminal as T
from ui_common import routes, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H, T0 = 3_600_000, 1_796_000_000_000
est = dict(state="ready", memory=140, similar=50, weight=44.5, lucky=11, p_target=0.62, p_stop=0.33, p_time=0.05,
           target_range=[0.44, 0.77], stop_range=[0.19, 0.51], avg_r=0.41, avg_lo=-0.05, avg_hi=0.87,
           groups_take=["Higher-timeframe trend: with"], groups_avoid=[], text="From the 50 most similar past setups ...")
t = dict(coin="BTC", setup="REVERSAL", side="long", entry_time=T0, signal_time=T0, exit_time=T0 + H, entry=100.0, stop=99.0,
         target=102.0, exit=102.0, qty=1, risk_usd=1.1, fees=0.1, why="target", r=1.6, pnl=1.6, reasons={}, brain=est, equity_after=10_000)
c = _setup.practice_candles(days=2, start_price=100); c["timestamp"] = c["timestamp"] - c["timestamp"].iloc[0] + T0 - 86_400_000
detail = T.safe_json(dict(trade=t, a=J.analyze(t, c, c, c, P.CONFIG, T0 + 10 * H)))
funnel = dict(since=T0, coins={"BTC": dict(found=9, taken=5, missed=0, skips={"brain": 3})})
bots = [dict(key="b3", name="Project", start=10_000, equity=10_000, closed=[dict(t, brain=None)], open=[], cfg=P.CONFIG, brain=None),
        dict(key="b5", name="Project + Breakeven", start=10_000, equity=10_000, closed=[t], open=[], cfg=P.CONFIG, funnel=funnel,
             brain=dict(memory=140, need=60, ready=True, take=[], avoid=[])),
        dict(key="b8", name="Project + Learned Filter", start=10_000, equity=10_000, closed=[t, dict(t, entry_time=T0 + 2 * H, exit_time=T0 + 3 * H, r=-1, pnl=-1.1, why="stop")], open=[], cfg=P.CONFIG,
             brain=dict(memory=300, need=60, ready=True, take=[], avoid=[], model=dict(state="checked", n=300, n_train=210, n_test=90,
                                                                                      edge=0.12, brier=0.2, brier_guess=0.23),
                        beliefs={"Higher-timeframe trend: with wins": T0 + 5 * H},
                        diary=[dict(t=T0 + 2 * H, what="started acting (60 finished setups)"), dict(t=T0 + 5 * H, what="learned: Higher-timeframe trend: with wins")],
                        growth=[[T0 + k * H, 20 * k, 10 * k] for k in range(1, 11)])),
        dict(key="b2", name="VWAP Reversion", start=10_000, equity=10_000, closed=[], open=[], cfg=P.CONFIG,
             brain=dict(memory=12, need=60, ready=False, take=[], avoid=[]))]
decs = [dict(bot="b5", rule="Project + Breakeven", kind="stop_to_be", value=-0.4 + 0.1 * (k % 3), t=T0 + k, coin="BTC") for k in range(40)]
data = T.safe_json(J.dashboard(bots, now=T0 + 10 * H, decisions=decs))
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1500, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.route('http://dash.test/journal', lambda r: r.fulfill(body=J.JOURNAL_PAGE, content_type='text/html'))
    pg.route('http://dash.test/api/journal*', lambda r: r.fulfill(body=data, content_type='application/json'))
    pg.route('http://dash.test/api/trade*', lambda r: r.fulfill(body=detail, content_type='application/json'))
    pg.goto('http://dash.test/journal'); pg.wait_for_timeout(1500)
    pg.click('#views button[data-v="bot"]'); pg.wait_for_timeout(400)
    for k, word in (("b3", "No brain: Project is the control group"), ("b5", "Brain: on."), ("b2", "Brain: learning."), ("b8", "Model: checked.")):
        pg.click(f'#bsel button[data-k="{k}"]'); pg.wait_for_timeout(500)
        check(f"Bot detail {k}: '{word}'", word in pg.inner_text('#sections'), pg.inner_text('#sections')[:160])
    pg.click('#bsel button[data-k="b5"]'); pg.wait_for_timeout(400)
    txt = pg.inner_text('#sections')
    check("Bot detail: says how many setups the brain skipped and how its estimates did", "Skipped 3 setups" in txt and "62%" in txt, txt[:400])
    pg.click('#views button[data-v="trades"]'); pg.wait_for_timeout(400)
    pg.locator('tr.t[data-b="b5"]').first.click(); pg.wait_for_timeout(1500)
    dt = pg.inner_text('#drawer')
    check("trade review: the brain's estimate at entry, with odds and likely ranges", "estimate at entry" in dt and "62%" in dt and "33%" in dt
          and "44%-77%" in dt and "It reached the target" in dt, dt[:500])
    check("trade review: says the estimate is for review only", "for review only" in dt)
    pg.screenshot(path=str(OUT / 'dash_brain_review.png'))
    pg.keyboard.press('Escape'); pg.wait_for_timeout(300)
    detail_p = T.safe_json(dict(trade=dict(t, brain=None), a=J.analyze(t, c, c, c, P.CONFIG, T0 + 10 * H)))
    pg.unroute('http://dash.test/api/trade*')
    pg.route('http://dash.test/api/trade*', lambda r: r.fulfill(body=detail_p, content_type='application/json'))
    pg.locator('tr.t[data-b="b3"]').first.click(); pg.wait_for_timeout(1200)
    check("trade review: no estimate box on a Project trade", "estimate at entry" not in pg.inner_text('#drawer'))
    pg.keyboard.press('Escape'); pg.wait_for_timeout(300)
    pg.click('#views button[data-v="brain"]'); pg.wait_for_timeout(800)
    bt = pg.inner_text('#sections'); picks = pg.inner_text('#bsel')
    check("Brain tab: opens on the Learned Filter, Project not offered", "Brain · Project + Learned Filter" in bt and "Project + Learned Filter" in picks
          and not pg.locator('#bsel button[data-k="b3"]').count(), picks)
    check("Brain tab: stage, what it learned, diary", "Stage: acting." in bt and "Higher-timeframe trend: with wins" in bt and "started acting" in bt, bt[:500])
    check("Brain tab: did the decisions help (Breakeven's stop to breakeven, with a verdict)", "Did the decisions help?" in bt
          and "Project + Breakeven" in bt and "40 known" in bt, bt[-900:])
    check("Brain tab: growth and learning-curve charts drawn", pg.locator('#brain_growth svg, #brain_growth canvas, #brain_growth .main-svg').count() > 0
          and pg.locator('#brain_curve svg, #brain_curve canvas, #brain_curve .main-svg').count() > 0)
    pg.screenshot(path=str(OUT / 'dash_brain_tab.png'), full_page=True)
    check("no page errors", not errs, errs[:3])
print(f"\n{sum(R)}/{len(R)} passed")
