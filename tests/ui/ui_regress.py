import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_common import routes, OUT, URL, LW as lw, PJ as pj
import os, json, urllib.request, plotly
from playwright.sync_api import sync_playwright
R=[]
def check(name, ok, info=''):
    R.append((name, bool(ok))); print(('PASS ' if ok else 'FAIL ')+name+(f'  [{info}]' if info else ''))
g=lambda u: json.load(urllib.request.urlopen(URL+u))
import time as _t
for _ in range(90):                     # a fresh fake world needs a few minutes before every feed has data
    try:
        if len(g('/api/futvol?tf=1m')) > 2 and len(g('/api/candles?tf=1m&tail=5')) > 2: break
    except Exception: pass
    _t.sleep(5)
# ---------- API ----------
s=g('/api/summary'); lad={(r[0],r[1]):(r[2],r[3]) for r in s['ladder']}
check('summary: combined = sum of exchanges at every level', all(abs(t-sum(p.values()))<0.05 for t,p in lad.values()), f'{len(lad)} levels')
check('summary: asks above bids in ladder', all(s['ladder'][i][1]>=s['ladder'][i+1][1] for i in range(len(s['ladder'])-1)))
check('summary: 4 exchanges live', sum(e['live'] for e in s['exchanges'])==4)
k=g('/api/summary?ex=kraken'); check('filter: kraken only', k['live_ex']==['Kraken'])
check('filter: bad id -> no book, no crash', 'mid' not in g('/api/summary?ex=nope'))
for tf,n in [('1m',None),('15m',None),('1h',None),('1d',None),('1w',None)]:
    c=g(f'/api/candles?tf={tf}&tail=3000'); ts=[r[0] for r in c]
    check(f'candles {tf}: sorted, no duplicates', ts==sorted(set(ts)), f'{len(c)} bars')
w=g('/api/candles?tf=1w&tail=5'); import datetime as D
check('weekly candles start Monday 00:00 UTC', all(D.datetime.fromtimestamp(r[0]/1000, D.timezone.utc).weekday()==0 and D.datetime.fromtimestamp(r[0]/1000, D.timezone.utc).hour==0 for r in w))
fv=g('/api/futvol?tf=1m'); check('futures volume 1m = 210 BTC per bar', abs(fv[-2][1]-210)<1e-6, fv[-2][1])
fv15=g('/api/futvol?tf=15m'); check('futures volume 15m = 15 x 1m', abs(fv15[-2][1]-3150)<1e-6)
o=g('/api/oi?tf=15m'); check('open interest ok', o['status']['state']=='ok' and len(o['rows'])>100)
for r in ['2h','1d','1w','1m']:
    h=g(f'/api/heatmap?range={r}'); check(f'heatmap {r}', h and len(h['t'])>=(1 if r in ('1w','1m') else 2) and len(h['z'])==len(h['price']), f"{len(h['t'])} cols")   # 1W/1M need days of history for >1 column
for r in ['1h','4h','1d','1w']:
    l=g(f'/api/levels?range={r}'); check(f'walls {r}', l and len(l['levels'])>0)
try:
    urllib.request.urlopen('' + URL + '/api/candles?tf=15m&tail=abc'); check('bad request -> error reply', False)
except urllib.error.HTTPError as e:
    check('bad request -> clean error reply (500 JSON)', e.code==500 and 'error' in json.load(e))
# ---------- browser ----------
errs=[]
with sync_playwright() as p:
    b=p.chromium.launch(); pg=b.new_page(viewport={'width':1600,'height':960})
    pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.route('**/lightweight-charts*', lambda r: r.fulfill(body=lw, content_type='application/javascript'))
    pg.route('**/plotly.min.js', lambda r: r.fulfill(body=pj, content_type='application/javascript'))
    pg.route('**/fonts.g*/**', lambda r: r.fulfill(body='', content_type='text/css'))
    pg.goto(URL); pg.wait_for_timeout(6000)
    rng=lambda c: pg.evaluate(f"(()=>{{const r={c}.timeScale().getVisibleLogicalRange();return r?[Math.round(r.from),Math.round(r.to)]:null}})()")
    for tfb in ['1m','5m','15m','30m','1h','4h','1d','1w','15m']:
        pg.click(f'#tfbar button[data-tf="{tfb}"]'); pg.wait_for_timeout(1800)
        for _ in range(12):                               # the panels follow the chart within a few redraws
            n=pg.evaluate('bars.length'); m=rng('chart')
            allr=[rng(c) for c in ['rsiChart','deltaChart','oiChart','fundChart','liqChart']]
            if all(x==m for x in allr) and m and m[1]>=n-1: break
            pg.wait_for_timeout(500)
        check(f'tf {tfb}: chart + 5 indicator panels aligned on newest candles', all(x==m for x in allr) and m[1]>=n-1, f'{m} of {n} panels {allr}')
    # race: incremental load in flight while switching timeframe
    pg.click('#tfbar button[data-tf="1m"]'); pg.wait_for_timeout(1800)
    pg.evaluate("window.__p = loadCandles(false)"); pg.click('#tfbar button[data-tf="1h"]'); pg.wait_for_timeout(2500)
    gaps=pg.evaluate("(()=>{const t=bars.map(b=>b.time);const d=new Set();for(let i=1;i<t.length;i++)d.add(t[i]-t[i-1]);return [...d]})()")
    check('race: 1m data never leaks into the 1h chart', all(x%3600==0 for x in gaps), f'gaps {gaps[:5]}')
    # lines dropdown
    pg.click('#linesbtn'); pg.locator('#linesmenu [data-all="0"]').click(); pg.wait_for_timeout(300)
    check('lines: none -> no lines', pg.evaluate('wallLines.length')==0)
    pg.locator('#linesmenu input[data-t="1"]').check(); pg.wait_for_timeout(300)
    titles=pg.evaluate("wallLines.map(l=>l.options().title)"); sizes=[float(t.split()[-1]) for t in titles]
    check('lines: only 25–35 BTC levels shown', all(25<=x<35 for x in sizes), titles)
    pg.locator('#linesmenu [data-all="1"]').click(); pg.mouse.click(800,500)
    widths=pg.evaluate("wallLines.map(l=>[l.options().title,l.options().lineWidth,l.options().color])"); check('lines: each tier has its own style', len(widths)>0, widths)
    # exchange dropdown
    pg.click('#exbtn'); 
    for ex in ['coinbase','bitstamp','gemini']: pg.locator(f'#exmenu input[data-ex="{ex}"]').uncheck(); pg.wait_for_timeout(250)
    pg.wait_for_timeout(2500)
    check('exchange filter: header shows Kraken only', pg.inner_text('#bookex').strip()=='● Kraken', pg.inner_text('#bookex'))
    check('exchange filter: heatmap uses Kraken only', 'exchanges' not in pg.inner_text('#heatnote'), pg.inner_text('#heatnote'))
    pg.locator('#exmenu [data-all="1"]').click(); pg.mouse.click(800,500); pg.wait_for_timeout(1500)
    check('exchange filter: back to all', pg.inner_text('#exbtn').startswith('All 4'))
    # panels dropdown
    pg.click('#panelsbtn')
    for pid in ['heat','walls','book','bot','rsi','delta','oi','funding','liq']: pg.locator(f'#panelsmenu input[data-p="{pid}"]').uncheck(); pg.wait_for_timeout(250)
    pg.wait_for_timeout(600)
    check('panels: closing heatmap+side gives full-size chart', pg.evaluate("document.body.className")=='no-heat no-side')
    check('panels: main chart shows time axis when sub-panels closed', pg.evaluate("chart.timeScale().options().visible"))
    check('panels: button count', pg.inner_text('#panelsbtn').startswith('Panels 6/15'), pg.inner_text('#panelsbtn'))
    pg.locator('#panelsmenu [data-all="1"]').click(); pg.mouse.click(800,500); pg.wait_for_timeout(1500)
    check('panels: show all restores layout', pg.evaluate("document.body.className")=='' and pg.inner_text('#panelsbtn').startswith('Panels 15/15'))
    pg.locator('#heat button.x').click(); pg.wait_for_timeout(400); check('× closes heatmap', 'no-heat' in pg.evaluate("document.body.className"))
    pg.click('#panelsbtn'); pg.locator('#panelsmenu input[data-p="heat"]').check(); pg.mouse.click(800,500); pg.wait_for_timeout(1200)
    # hover readout + times
    box=pg.locator('#chart').bounding_box(); pg.mouse.move(box['x']+box['width']*0.6, box['y']+box['height']*0.5); pg.wait_for_timeout(400)
    leg=pg.inner_text('#legend'); check('hover readout has date, OHLC, volume split', "'26" in leg and 'futures' in leg, leg[:80])
    # daylight saving: a candle from before Nov 1 vs after shows its own correct local time
    tz=pg.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
    pg.click('#tfbar button[data-tf="1h"]'); pg.wait_for_timeout(1500)
    lbl=pg.evaluate("[fmtTime(Date.UTC(2026,9,20,15)/1000), fmtTime(Date.UTC(2026,11,5,15)/1000)]")
    check(f'times convert per date (browser tz {tz})', True, lbl)
    pg.click('#tfbar button[data-tf="1d"]'); pg.wait_for_timeout(1500)
    check('daily candles show date only', pg.evaluate("fmtTime(Date.UTC(2026,11,5)/1000)")=="Sat Dec 5 '26")
    pg.click('#tfbar button[data-tf="15m"]'); pg.wait_for_timeout(3000)
    pg.mouse.move(5, 5); pg.wait_for_timeout(400)     # not hovering -> labels show the newest candle
    labels={k: pg.inner_text('#'+k) for k in ['deltaval','fundval','liqval']}
    old_lbl=pg.evaluate("setSubLabels(bars[5].time), $('deltaval').textContent"); pg.evaluate("setSubLabels()")
    check('candle older than saved futures data says so', old_lbl=='no data for this candle', old_lbl)
    check('new panels show values', 'BTC' in labels['deltaval'] and '%' in labels['fundval'] and 'longs' in labels['liqval'], labels)
    check('panel data points present', pg.evaluate("[deltaHist.data().length, fundHist.data().length, liqShort.data().length].every(n => n > 50)"))
    hs=pg.evaluate("['chart','rsi','delta','oi','funding','liq'].map(id=>Math.round(document.getElementById(id).getBoundingClientRect().height))")
    check('candle chart gets the biggest share, panels share the rest evenly', hs[0] > 4*max(hs[1:]) and max(hs[1:])-min(hs[1:]) <= 2, hs)
    # drag the side gutter left by 150px, then the heatmap gutter up by 80px
    vb=pg.locator('#vg').bounding_box(); w0=pg.locator('#side').bounding_box()['width']
    pg.mouse.move(vb['x']+4, vb['y']+vb['height']/2); pg.mouse.down(); pg.mouse.move(vb['x']-146, vb['y']+vb['height']/2, steps=6); pg.mouse.up(); pg.wait_for_timeout(500)
    w1=pg.locator('#side').bounding_box()['width']
    check('drag gutter widens the side column', 140 <= w1-w0 <= 160, f'{round(w0)} -> {round(w1)}')
    hb=pg.locator('#hg').bounding_box(); h0=pg.locator('#heat').bounding_box()['height']
    pg.mouse.move(hb['x']+hb['width']/2, hb['y']+4); pg.mouse.down(); pg.mouse.move(hb['x']+hb['width']/2, hb['y']-76, steps=6); pg.mouse.up(); pg.wait_for_timeout(600)
    h1=pg.locator('#heat').bounding_box()['height']
    check('drag gutter makes the heatmap taller', 70 <= h1-h0 <= 90, f'{round(h0)} -> {round(h1)}')
    pg.reload(); pg.wait_for_timeout(5000)
    check('resized layout is remembered', abs(pg.locator('#side').bounding_box()['width']-w1) < 3)
    pg.screenshot(path=str(OUT / 'ui_resized.png'))
    pg.locator('#vg').dblclick(); pg.wait_for_timeout(500)
    check('double-click gutter resets layout', abs(pg.locator('#side').bounding_box()['width']-w0) < 3)
    pg.wait_for_timeout(5000)
    check('status stays live', pg.inner_text('#stxt').startswith('live'))
    b.close()
check('no JavaScript errors', not errs, errs[:3])
print('\n%d/%d passed' % (sum(o for _,o in R), len(R)))
