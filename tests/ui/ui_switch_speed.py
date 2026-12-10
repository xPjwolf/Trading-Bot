"""Switching speed: charts you've seen come back instantly from memory and only the new candles are fetched;
futures panels are asked for together with the candles; the browser reuses its connections.
Run with the fake world:  python tests/ui/run_fake.py &   then   python tests/ui/ui_switch_speed.py"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import json, time, urllib.request
from playwright.sync_api import sync_playwright
from ui_common import routes, URL, OUT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
STEP = dict(zip(['1m', '5m', '15m', '1h', '4h'], [60, 300, 900, 3600, 14400]))
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={'width': 1600, 'height': 950}); routes(pg)
    errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    reqs = []                                            # (time, url) of every request the page sends
    pg.on('request', lambda r: reqs.append((time.time(), r.url)))
    done = {}                                            # url -> time its answer arrived
    pg.on('requestfinished', lambda r: done.setdefault(r.url, time.time()))
    pg.goto(URL); pg.evaluate("localStorage.clear()"); pg.goto(URL); pg.wait_for_timeout(6000)
    pg.evaluate("switchCoin('BTC')")
    pg.click('#tfbar button[data-tf="15m"]'); pg.wait_for_function("bars.length > 100 && bars[1].time - bars[0].time === 900", timeout=15000)
    pg.wait_for_timeout(1500)

    def switch(tf):
        reqs.clear(); done.clear()
        t0 = time.time(); pg.click(f'#tfbar button[data-tf="{tf}"]')
        pg.wait_for_function(f"bars.length > 10 && bars[1].time - bars[0].time === {STEP[tf]}", timeout=15000)
        return time.time() - t0

    first = switch('1h'); pg.wait_for_timeout(1500)
    full_1h = [u for _, u in reqs if '/api/candles' in u and 'tail=3000' in u and 'since=' not in u]
    check("first visit to 1h downloads its history", len(full_1h) == 1, f"{first:.2f}s")
    c_t = min(t for t, u in reqs if '/api/candles' in u and 'tail=3000' in u)
    c_done = min(t for u, t in done.items() if '/api/candles' in u and 'tail=3000' in u)
    fut = [(t, u) for t, u in reqs if '/api/futvol' in u and 'tf=1h' in u]
    check("futures volume is asked for together with the candles (not after)", fut and fut[0][0] <= c_done,
          f"futvol sent {1000 * (fut[0][0] - c_t):.0f} ms after candles; candles answered after {1000 * (c_done - c_t):.0f} ms" if fut else "never sent")
    check("futures volume asked once on the switch (no duplicate request)", len(fut) == 1, len(fut))

    back = switch('15m')
    full_15 = [u for _, u in reqs if '/api/candles' in u and 'tail=3000' in u and 'since=' not in u]
    check("back to 15m: chart comes from memory, no 3000-candle download", not full_15, full_15[:1])
    check("back to 15m is fast (< 0.5s)", back < 0.5, f"{back:.2f}s (first 1h visit {first:.2f}s)")
    pg.wait_for_timeout(1500)
    since = [u for _, u in reqs if '/api/candles' in u and 'since=' in u]
    check("then only the newer candles are fetched (since=)", len(since) == 1, since[:1])

    # after topping up, the chart must match the terminal exactly
    pg.wait_for_timeout(2500)
    srv = json.loads(urllib.request.urlopen(URL + "/api/candles?tf=15m&tail=3000&coin=BTC").read())
    page = pg.evaluate("bars.map(b => [b.time, b.open, b.close])")
    srv_t = [int(r[0] / 1000) for r in srv]
    check("remembered + topped-up chart has the same candles as the terminal",
          [x[0] for x in page[-len(srv_t):]][:-1] == srv_t[:-1] and len(page) >= len(srv_t) - 1, (len(page), len(srv_t)))
    check("its candle values match too", all(abs(a[2] - s[4]) < 1e-6 for a, s in zip(page[-50:-1], srv[-50:-1])))
    check("chart has no duplicate or out-of-order candles", all(page[i][0] < page[i + 1][0] for i in range(len(page) - 1)))

    # coin switch: away and back
    pg.evaluate("switchCoin('ETH')"); pg.wait_for_function("bars.length > 100 && bars[bars.length-1].close < 10000", timeout=15000)
    pg.wait_for_timeout(1500)
    reqs.clear(); t0 = time.time()
    pg.evaluate("switchCoin('BTC')"); pg.wait_for_function("bars.length > 100 && bars[bars.length-1].close > 10000", timeout=15000)
    dt = time.time() - t0
    check("back to BTC: chart comes from memory (< 0.5s)", dt < 0.5 and not [u for _, u in reqs if 'tail=3000' in u and 'since=' not in u], f"{dt:.2f}s")
    pg.wait_for_timeout(3000)
    check("BTC futures panels refill after coin switch", pg.evaluate("futV.size") > 0, pg.evaluate("futV.size"))

    # live updates still flow into the chart (and the memory)
    last0 = pg.evaluate("bars[bars.length-1].close"); pg.wait_for_timeout(6000)
    check("live candle keeps updating", pg.evaluate("bars[bars.length-1].close") != last0 or pg.evaluate("chartCache.get('BTC|15m').at") > time.time() * 1000 - 5000)

    # connection reuse: Chrome reports which connection each request used
    ids = pg.evaluate("""() => new Set(performance.getEntriesByType('resource').filter(e => e.name.includes('/api/'))
                              .map(e => e.connectEnd - e.connectStart === 0 ? 'reused' : 'new').slice(-60)).has('reused')""")
    newc = pg.evaluate("performance.getEntriesByType('resource').filter(e => e.name.includes('/api/')).slice(-60).filter(e => e.connectEnd - e.connectStart > 0).length")
    check("browser reuses its connections (most requests open no new one)", ids and newc <= 6, f"{newc} of the last 60 opened a new connection")
    pg.screenshot(path=str(OUT / 'switch_speed.png'))
    check("no page errors", not errs, errs[:3])
print(f"\n{sum(R)}/{len(R)} passed")
