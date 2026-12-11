"""Bot panel is tidy: a small range symbol (no big box), and "Looking for a trade" is a closed drop-down that shows
ONE entry strategy and what it needs. Run with the fake world:  python tests/ui/run_fake.py &  then  python tests/ui/ui_bot_panel.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto(URL); pg.evaluate("localStorage.clear()"); pg.reload(); pg.wait_for_timeout(7000)
    check("old purple box (RSI timing, 'LOOKING FOR AN ENTRY', 'learned on other timeframes') is gone",
          pg.locator('#botgate').count() == 0 and 'RSI must turn' not in pg.inner_text('#botsec') and 'learned on other' not in pg.inner_text('#botsec'))
    check("'Looking for a trade' starts closed: nothing listed under it", pg.inner_text('#botcheck').strip() == '' and 'looking for a trade' in pg.inner_text('#botsec').lower())
    # range symbol
    pg.evaluate("botsData[botTab].coins[coin].gate = Object.assign({}, botsData[botTab].coins[coin].gate, { range: { bot: 100, top: 110, since: Date.now() - 3600000 }, range_factor: 0.7 }); renderBot()")
    check("range mode on: just a small symbol", pg.inner_text('#botrange') == '↔' and 'RANGE MODE' not in pg.inner_text('#botsec'), pg.inner_text('#botrange'))
    check("...hover shows the range", '100' in (pg.get_attribute('#botrange', 'title') or '') and '70%' in (pg.get_attribute('#botrange', 'title') or ''))
    pg.evaluate("delete botsData[botTab].coins[coin].gate.range; renderBot()")
    check("range mode off: no symbol", pg.inner_text('#botrange') == '')
    # open the drop-down
    pg.click('#botchk_hdr'); pg.wait_for_timeout(2600)
    n = pg.locator('#botpick option').count()
    check("open: a drop-down lists the entry strategies", n >= 2, n)
    check("open: only ONE strategy's conditions are shown", pg.locator('#botpickbody .cki').count() > 0 and pg.locator('.ck').count() == 0)
    first = pg.inner_text('#botpickbody')
    pg.evaluate("window.__sel = document.getElementById('botpick')")
    pg.select_option('#botpick', index=1 if pg.input_value('#botpick') == pg.locator('#botpick option').nth(0).get_attribute('value') else 0)
    pg.wait_for_timeout(300)
    check("picking another strategy shows that one's conditions", pg.inner_text('#botpickbody') != first)
    pg.wait_for_timeout(5000)
    check("the drop-down isn't rebuilt by the 2-second refresh (it would snap shut)", pg.evaluate("window.__sel === document.getElementById('botpick')"))
    check("...and keeps the pick", pg.evaluate("document.getElementById('botpick').value === ckPick"))
    pg.screenshot(path=str(OUT / 'bot_panel_open.png'))
    for k in ('b6', 'b9', 'b2', 'b3'):
        pg.click(f'#bottabs button[data-b="{k}"]'); pg.wait_for_timeout(2800)
        check(f"tab {k}: drop-down still works", pg.locator('#botpick option').count() >= 1 and pg.locator('#botpickbody .cki').count() > 0,
              (pg.locator('#botpick option').count(), pg.inner_text('#botcheck')[:60]))
    pg.reload(); pg.wait_for_timeout(6000)
    check("open/closed choice is remembered after a reload", pg.locator('#botpick').count() == 1)
    pg.click('#botchk_hdr'); pg.wait_for_timeout(2600)
    check("click again: closed and empty", pg.inner_text('#botcheck').strip() == '' and pg.locator('#botpick').count() == 0)
    pg.screenshot(path=str(OUT / 'bot_panel_closed.png'))
    check("no page errors", not errs, errs)
    b.close()
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
