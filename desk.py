"""desk.py - the Trading Desk: a modern, view-only screen with live charts for the coins the terminal follows.

    python desk.py            # opens http://localhost:8810 with live public prices from Coinbase
    python desk.py --demo     # made-up prices only, no internet needed
    python desk.py --no-open  # don't open the browser

What it shows: a "signal wheel" where the 8 paper bots take turns checking a coin, a radar of recent scans, a
big candle chart with entries/exits, a bot log, an entries table and a bar of real coin information (price,
24h change and range, volume, spread, order-book balance) per coin.

View only, on purpose:
- It reads public market data (no keys, no account) and keeps it in memory for a few seconds. It writes no files
  and never touches data/, the paper accounts, the bots or their brains.
- The bots' "thinking" on the wheel, the log and the entries are an ANIMATION on top of real prices. They are not
  the bots' real decisions or trades, and the page says so (DEMO label). Wiring in the bots' real paper accounts is
  a later, separate step.
- It listens on this PC only (127.0.0.1) and answers GET requests only.
"""
import argparse
import json
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import coins

PORT = 8810                                        # outside the terminal's ports 8765-8799 (phone view included)
API = "https://api.exchange.coinbase.com"          # Coinbase's public market data (no key; the terminal uses it too)
TIMEFRAMES = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}
TTL = {"candles": 15, "stats": 10, "book": 5, "spark": 120}   # seconds a public answer is reused
USER_AGENT = "trading-desk/1.0"


def product(coin):
    return coins.COINS[coin]["symbol"].replace("/", "-")


# ---------------------------------------------------------------- public market data (cached, read only)
class Market:
    """Fetches Coinbase's public candles, 24h stats and order book, reusing each answer for a few seconds so the
    page can refresh often without pestering the exchange. fetch(url) -> parsed JSON; tests replace it."""

    def __init__(self, fetch=None, demo=False):
        self.fetch = fetch or self._fetch
        self.demo = demo
        self._cache, self._lock = {}, threading.Lock()

    @staticmethod
    def _fetch(url):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))

    def _get(self, kind, url):
        now = time.time()
        with self._lock:
            hit = self._cache.get(url)
            if hit and now - hit[0] < TTL[kind]:
                return hit[1]
        data = self.fetch(url)
        with self._lock:
            self._cache[url] = (now, data)
        return data

    def candles(self, coin, tf):
        """Oldest-first [time_s, open, high, low, close, volume] (Coinbase sends newest-first, low/high first)."""
        rows = self._get("candles", f"{API}/products/{product(coin)}/candles?granularity={TIMEFRAMES[tf]}")
        out = sorted(([int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5])]
                      for r in rows if len(r) >= 6), key=lambda r: r[0])
        return out[-300:]

    def ticker(self, coin):
        """Price, 24h change/range/volume, best bid/ask, spread and how bids compare with asks near the price."""
        p = product(coin)
        s = self._get("stats", f"{API}/products/{p}/stats")
        last, open_ = float(s["last"]), float(s["open"])
        out = dict(coin=coin, name=coins.COINS[coin]["name"], last=last, open=open_,
                   change=(last / open_ - 1) * 100 if open_ else 0.0,
                   high=float(s["high"]), low=float(s["low"]), volume=float(s["volume"]) * last)
        try:
            book = self._get("book", f"{API}/products/{p}/book?level=2")
            bids = [(float(b[0]), float(b[1])) for b in book.get("bids", [])]
            asks = [(float(a[0]), float(a[1])) for a in book.get("asks", [])]
            if bids and asks:
                bid, ask = bids[0][0], asks[0][0]
                mid = (bid + ask) / 2
                near_b = sum(q * px for px, q in bids if px >= mid * 0.995)
                near_a = sum(q * px for px, q in asks if px <= mid * 1.005)
                out.update(bid=bid, ask=ask, spread=(ask - bid) / mid * 100,
                           bid_usd=near_b, ask_usd=near_a,
                           balance=near_b / (near_b + near_a) * 100 if near_b + near_a else 50.0)
        except Exception:                          # noqa: BLE001  (the book is extra; stats alone still show)
            pass
        try:
            hourly = self._get("spark", f"{API}/products/{p}/candles?granularity=3600")
            out["spark"] = [float(r[4]) for r in sorted(hourly, key=lambda r: r[0])[-24:]]
        except Exception:                          # noqa: BLE001
            pass
        return out


def answer(market, path, query):
    """(status, dict) for a GET address. Any failure to reach the exchange is a normal answer with ok=False, so the
    page switches that part to made-up data instead of breaking."""
    if path == "/api/info":
        return 200, dict(ok=True, demo=market.demo, coins=[dict(coin=c, name=coins.COINS[c]["name"])
                                                            for c in coins.ORDER], timeframes=list(TIMEFRAMES))
    if path == "/api/market":
        coin, tf = query.get("coin", "BTC"), query.get("tf", "5m")
        if coin not in coins.COINS or tf not in TIMEFRAMES:
            return 400, dict(ok=False, error="unknown coin or timeframe")
        if market.demo:
            return 200, dict(ok=False, demo=True)
        try:
            return 200, dict(ok=True, coin=coin, tf=tf, candles=market.candles(coin, tf))
        except Exception as e:                     # noqa: BLE001
            return 200, dict(ok=False, error=f"{type(e).__name__}")
    if path == "/api/tickers":
        if market.demo:
            return 200, dict(ok=False, demo=True)
        out, errors = {}, 0
        for c in coins.ORDER:
            try:
                out[c] = market.ticker(c)
            except Exception:                      # noqa: BLE001
                errors += 1
        return 200, dict(ok=bool(out), tickers=out, errors=errors)
    return 404, dict(ok=False, error="not found")


class Handler(BaseHTTPRequestHandler):
    market = None
    protocol_version = "HTTP/1.1"

    def _send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):                              # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        status, data = answer(self.market, u.path, q)
        self._send(status, json.dumps(data).encode("utf-8"), "application/json")

    def _refuse(self):
        self._send(405, b'{"ok": false, "error": "view only"}', "application/json")

    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse  # noqa: N815

    def log_message(self, *a):                     # quiet console
        pass


def start(port=PORT, demo=False, fetch=None):
    """Start the desk server on 127.0.0.1 in a background thread and return it (port 0 = any free port)."""
    handler = type("DeskHandler", (Handler,), {"market": Market(fetch=fetch, demo=demo)})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="desk").start()
    return srv


def main(argv=None):
    ap = argparse.ArgumentParser(description="Trading Desk: view-only charts and bot wheel")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--demo", action="store_true", help="made-up prices only, no internet")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    a = ap.parse_args(argv)
    srv = start(a.port, demo=a.demo)
    url = f"http://localhost:{srv.server_address[1]}"
    print(f"Trading Desk running at {url}  (view only{', made-up prices' if a.demo else ''}). Ctrl+C to stop.")
    if not a.no_open:
        webbrowser.open(url)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


# ---------------------------------------------------------------- the page
PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Trading Desk</title>
<style>
:root{--bg:#0D1117;--panel:#151B23;--line:#293341;--txt:#E6EDF3;--dim:#8B98A9;--mute:#5C6878;--up:#3DDC97;--dn:#FF6B6B;--amb:#F2B84B;
--sans:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--mono:ui-monospace,"SF Mono","Cascadia Mono",Consolas,monospace}
*{box-sizing:border-box}html,body{overflow-x:hidden;margin:0;background:var(--bg);color:var(--txt);font:13px/1.4 var(--sans)}
.num,.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.up{color:var(--up)}.dn{color:var(--dn)}.amb{color:var(--amb)}.dim{color:var(--dim)}
.wrap{max-width:1600px;margin:0 auto;padding:0 14px 64px}
header{display:flex;align-items:center;gap:12px;height:52px;border-bottom:1px solid var(--line);margin:0 -14px 12px;padding:0 14px}
.brand{white-space:nowrap;display:flex;align-items:center;gap:8px;font-weight:650;font-size:15px;letter-spacing:-.2px}
.status{display:flex;align-items:center;gap:6px;color:var(--dim);font-size:12px;white-space:nowrap;min-width:0}
.sdot{width:7px;height:7px;border-radius:50%;background:var(--up)}.sdot.amb{background:var(--amb)}
.demo{display:inline-block;font:600 10px var(--sans);letter-spacing:.6px;color:var(--amb);border:1px solid #5a4a22;border-radius:4px;padding:0 5px;line-height:16px;vertical-align:1px}
.bal{margin-left:auto;text-align:right;line-height:1.15}.bal .k{font-size:11px;color:var(--dim)}.bal .v{font:600 18px var(--mono);font-variant-numeric:tabular-nums}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px;min-width:0}
.ph{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600;color:var(--dim);margin-bottom:8px}.ph .r{margin-left:auto;font-weight:400}
.main{display:grid;grid-template-columns:minmax(0,1fr) 340px;grid-template-areas:"chart sig" "sub sig";align-items:start;gap:12px}
.chartP{grid-area:chart}.sig{grid-area:sig}.sub2{grid-area:sub}
.chartHead{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.chartHead .pair{font-weight:650;font-size:16px}.chartHead .px{font:600 22px var(--mono);font-variant-numeric:tabular-nums}
.tabs{display:flex;gap:4px}.tabs.r{margin-left:auto}
.tabs button{background:transparent;color:var(--dim);border:1px solid var(--line);border-radius:6px;font:500 12px var(--sans);padding:3px 9px;cursor:pointer}
.tabs button.on{background:#1F2833;color:var(--txt);border-color:#3A4656}
.chartP{display:flex;flex-direction:column}.cwrap{position:relative;height:400px;margin-top:8px}   /* plot incl. volume: 400 px on desktop (ChatGPT #269) */#chart{position:absolute;inset:0;width:100%;height:100%;display:block;cursor:crosshair;touch-action:pan-y}
.legend{font-size:11px;color:var(--dim);margin-top:4px}.legend i{display:inline-block;width:10px;height:2px;vertical-align:3px;margin:0 4px 0 10px}
#marks{position:absolute;inset:0;pointer-events:none}
.mk{position:absolute;left:6px;height:18px;pointer-events:auto;background:#0D1117;border:1px solid #8B98A9;border-radius:4px;color:#E6EDF3;font:600 11px var(--sans);padding:0 6px;cursor:pointer;line-height:16px}
.mk:focus-visible{outline:2px solid #E6EDF3;outline-offset:2px}
#tip{position:absolute;display:none;background:#0D1117;border:1px solid #3A4656;border-radius:6px;padding:6px 8px;font:12px var(--mono);pointer-events:none;z-index:3;white-space:nowrap}
.sig{display:flex;flex-direction:column;gap:10px}
#wheel{width:100%;height:230px;display:block}
.verdict{display:flex;align-items:center;gap:10px}
.vtag{font:700 15px var(--mono);padding:4px 12px;border-radius:6px;border:1px solid var(--line);color:var(--dim);min-width:92px;text-align:center}
.vtag.BUY{color:var(--up);border-color:#2a6a52;background:#12261f}.vtag.SKIP{color:var(--dim)}.vtag.SELL,.vtag.STOP{color:var(--dn);border-color:#6a2f35;background:#2a1719}
.vtag.CHECKING{color:var(--amb);border-color:#5a4a22}
.why{font-size:12px;color:var(--dim);margin-top:4px}
.kv{display:flex;justify-content:space-between;font-size:12px;margin:3px 0;color:var(--dim)}.kv b{color:var(--txt);font:500 12px var(--mono);font-variant-numeric:tabular-nums}
.checks .row{display:grid;grid-template-columns:74px 1fr 42px;align-items:center;gap:8px;font-size:12px;margin:5px 0}
.checks .bar{height:4px;background:#1F2833;border-radius:2px}.checks .bar i{display:block;height:100%;border-radius:2px;background:#4A5A6E}
.checks .row.on span:first-child{color:var(--amb)}
.sub2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.log{max-height:280px;overflow:auto}
.log .e{display:grid;grid-template-columns:42px 44px 40px 1fr auto;gap:8px;padding:5px 0;border-bottom:1px solid #1F2833;font-size:12px}
.log .e .t{color:var(--mute)}.tag{font:600 11px var(--mono)}.tag.BUY{color:var(--up)}.tag.SKIP{color:var(--mute)}.tag.SELL,.tag.STOP{color:var(--dn)}
table{width:100%;border-collapse:collapse;font-size:12px}th{font-weight:500;color:var(--dim);text-align:left;padding:4px;border-bottom:1px solid var(--line)}
td{padding:5px 4px;border-bottom:1px solid #1F2833}td.n,th.n{text-align:right}
details.logbox summary{list-style:none;cursor:pointer}details.logbox summary::-webkit-details-marker{display:none}
.strip{position:fixed;left:0;right:0;bottom:0;background:#0D1117f2;border-top:1px solid var(--line);z-index:5}
.strip .in{max-width:1600px;margin:0 auto;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));overflow-x:auto;scrollbar-width:none}
.cc{display:grid;grid-template-columns:38px 1fr auto 60px;grid-template-rows:auto auto;column-gap:8px;padding:6px 14px;border-right:1px solid var(--line);cursor:pointer;min-width:0}
.cc:last-child{border-right:0}.cc.on{background:#151B23;box-shadow:inset 0 2px 0 var(--txt)}
.cc .sym{font-weight:650;grid-row:1/3;align-self:center}.cc .p{font:600 13px var(--mono);font-variant-numeric:tabular-nums}
.cc .c{font:500 12px var(--mono);text-align:right;font-variant-numeric:tabular-nums}
.srcl{font-size:11px;color:var(--dim)}.cc .sr{margin-left:auto}
.cc .spk{grid-column:4;grid-row:1/3;width:60px;height:26px;align-self:center}.cc .m{grid-column:2/4;display:flex;gap:10px;font:11px var(--mono);color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden}
.note{font-size:11px;color:var(--mute);margin-top:10px}
@media (max-width:900px){.wrap{padding:0 10px 70px}header{margin:0 -10px 10px;padding:0 10px}
 .main,.sub2{grid-template-columns:1fr}.main{grid-template-areas:"chart" "sig" "sub"}.cwrap{height:300px}.chartHead .px{font-size:20px}.tabs.r{margin-left:0}
 .bal .v{font-size:15px}.status .src{display:none}#wheel{height:150px}.sigGrid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
 .strip .in{display:flex}.cc{flex:0 0 76%;scroll-snap-align:start}.strip .in{scroll-snap-type:x mandatory}
 .log{max-height:none}}
@media (min-width:901px){details.logbox>summary{pointer-events:none}}
</style></head><body><div class="wrap">
<header>
 <div class="brand"><svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true"><line x1="7" y1="2" x2="7" y2="20" stroke="#3DDC97" stroke-width="1.5"/><rect x="4" y="6" width="6" height="9" rx="1" fill="#3DDC97"/><line x1="15" y1="4" x2="15" y2="19" stroke="#FF6B6B" stroke-width="1.5"/><rect x="12" y="8" width="6" height="7" rx="1" fill="#FF6B6B"/></svg>Trading Desk</div>
 <div class="status"><span class="sdot amb" id="sdot"></span><span id="srcTxt">Market data: connecting…</span></div>
 <div class="bal"><div class="k">Balance, 8 bots <span class="demo">DEMO</span></div><div class="v" id="bal">$80,000.00</div></div>
</header>

<div class="main">
 <div class="panel chartP">
  <div class="chartHead"><span class="pair" id="pair">BTC/USD</span><span class="px" id="cpx">–</span><span class="num" id="cchg"></span><span class="num dim" id="cdet"></span><span class="srcl" id="csrc"></span>
   <div class="tabs" id="ctabs"></div><div class="tabs r" id="tfs"></div></div>
  <div class="cwrap"><canvas id="chart"></canvas><div id="marks"></div><div id="tip" role="tooltip"></div></div>
  <div class="legend"><i style="background:#F2B84B"></i>EMA 9<i style="background:#8FA3FF"></i>EMA 21<i style="background:#E6EDF3;height:0;border-top:1px dashed #E6EDF3"></i>bot entry<i style="height:0;border-top:1px dashed #FF6B6B"></i>stop <span class="demo" style="margin-left:6px">DEMO</span> entries and stops</div>
 </div>
 <div class="panel sig">
  <div class="ph">Signal <span class="demo">DEMO</span><span class="r" id="vCoin"></span></div>
  <canvas id="wheel"></canvas>
  <div><div class="verdict"><span class="vtag" id="verdict">…</span><span class="dim" id="vWho"></span></div><div class="why" id="vWhy">warming up</div></div>
  <div class="sigGrid">
   <div class="checks" id="checkBars"></div>
   <div><div class="ph" style="margin:6px 0 4px">Last position <span class="demo">DEMO</span></div>
    <div class="kv">Coin<b id="pCoin">–</b></div><div class="kv">Bot<b id="pBot">–</b></div><div class="kv">Entry<b id="pEntry">–</b></div>
    <div class="kv">Now<b id="pNow">–</b></div><div class="kv">P&amp;L<b id="pPnl">–</b></div>
    <div class="kv" style="margin-top:8px">Scans<b id="sScans">0</b></div><div class="kv">Passed / blocked<b id="sPB">0 / 0</b></div><div class="kv">Win rate<b id="wWin">–</b></div></div>
  </div>
 </div>
<div class="sub2">
 <div class="panel"><details class="logbox" id="logbox" open><summary class="ph">Bot log <span class="demo">DEMO</span><span class="r" id="logSum">newest first</span></summary><div class="log" id="log"></div></details></div>
 <div class="panel"><div class="ph">Entries <span class="demo">DEMO</span><span class="r" id="entSum"></span></div>
  <table><thead><tr><th>Time</th><th>Coin</th><th>Bot</th><th class="n">Entry</th><th class="n">Move</th><th class="n">Result</th></tr></thead><tbody id="ent"></tbody></table></div>
</div>
</div>

<div class="note">Prices, candles and the coin strip are market data (source and time at the top). Everything marked DEMO is an animation: not the bots' real decisions, positions or trades.</div>
</div>
<div class="strip"><div class="in" id="strip"></div></div>
<script>
const $=id=>document.getElementById(id);
const CALM=matchMedia("(prefers-reduced-motion: reduce)").matches;
const BOTS=[["VWAP","#6EA8FE"],["PROJECT","#F2B84B"],["SMART","#3DDC97"],["BE","#5CC8D7"],["TREND","#B392F0"],["FLOOR","#F0883E"],["LEARN","#E38FD1"],["AMD","#FF6B6B"]]
 .map(([n,c],i)=>({n,c,i,cash:10000,pos:{}}));
const CHECKS=["Trend","RSI","Volume","Book","Range","ATR"];
const DEMO_PX={BTC:90000,ETH:3200,SOL:140,ZEC:420};
const P=new URLSearchParams(location.search);
const S={coin:"BTC",tf:"5m",coins:["BTC","ETH","SOL","ZEC"],candles:{},tick:{},src:{},
 scans:0,pass:0,block:0,checkStats:CHECKS.map(()=>[0,0]),log:[],trades:[],last:null,markers:[]};
const fmt=(v,d)=>{if(v==null||isNaN(v))return"–";d=d??(v>=10?2:4);return v.toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d})};
const usd=v=>(v<0?"-$":"$")+fmt(Math.abs(v),2);const sgn=v=>(v>=0?"+":"−")+fmt(Math.abs(v),2);const pct=v=>(v>=0?"+":"−")+Math.abs(v).toFixed(2)+"%";
const big=v=>v>=1e9?(v/1e9).toFixed(2)+"B":v>=1e6?(v/1e6).toFixed(1)+"M":v>=1e3?(v/1e3).toFixed(0)+"K":fmt(v,0);
const hhmm=t=>new Date(t).toTimeString().slice(0,5);const hms=t=>new Date(t).toTimeString().slice(0,8);
function fit(c){const r=c.getBoundingClientRect(),d=window.devicePixelRatio||1;if(c.width!==Math.round(r.width*d)||c.height!==Math.round(r.height*d)){c.width=Math.round(r.width*d);c.height=Math.round(r.height*d)}const x=c.getContext("2d");x.setTransform(d,0,0,d,0,0);return[x,r.width,r.height]}

// ---------- made-up prices (offline, --demo, or the exchange can't be reached)
function demoCandles(coin,tf){const sec={"1m":60,"5m":300,"15m":900,"1h":3600}[tf];let p=DEMO_PX[coin],out=[];let seed=coin.charCodeAt(0)*31+sec;
 const rnd=()=>{seed=(seed*16807)%2147483647;return seed/2147483647};const now=Math.floor(Date.now()/1000/sec)*sec;let drift=0;
 for(let i=199;i>=0;i--){if(i%40===0)drift=(rnd()-.5)*.0012;const o=p,c=o*(1+drift+(rnd()-.5)*.006*Math.sqrt(sec/300));
  const h=Math.max(o,c)*(1+rnd()*.002),l=Math.min(o,c)*(1-rnd()*.002);out.push([now-i*sec,o,h,l,c,(.4+rnd())*1000/p*1e3]);p=c}
 const k=DEMO_PX[coin]/p;return out.map(r=>[r[0],r[1]*k,r[2]*k,r[3]*k,r[4]*k,r[5]/k])}
function demoTick(coin){const cs=S.candles[coin+"|1h"]||demoCandles(coin,"1h");const day=cs.slice(-24),last=cs[cs.length-1][4],o=day[0][1];
 return{coin,last,open:o,change:(last/o-1)*100,high:Math.max(...day.map(r=>r[2])),low:Math.min(...day.map(r=>r[3])),
 volume:day.reduce((a,r)=>a+r[5]*r[4],0),spread:.01,balance:50+18*Math.sin(Date.now()/9e4+S.coins.indexOf(coin)*1.9),spark:day.map(r=>r[4])}}
function wiggle(){const f={};for(const c of S.coins)f[c]=1+(Math.random()-.5)*.0012;   // only synthetic surfaces move by themselves
 for(const k in S.candles){if(srcKind("c:"+k)!=="syn")continue;const cs=S.candles[k],b=cs[cs.length-1],c=b[4]*f[k.split("|")[0]];b[4]=c;b[2]=Math.max(b[2],c);b[3]=Math.min(b[3],c)}
 for(const c of S.coins)if(srcKind("t:"+c)==="syn")S.tick[c]=demoTick(c)}

// ---------- data
async function j(u){const r=await fetch(u,{cache:"no-store"});return r.json()}
// Every surface keeps its own source: the chart's candles ("c:BTC|5m") and each coin card ("t:BTC").
// cb = Coinbase answer, stale = a Coinbase answer older than STALE_MS that is still shown, syn = synthetic prices.
const STALE_MS=60000;
function setSrc(id,kind){S.src[id]=kind==="cb"?{kind,t:Date.now()}:{kind}}
function srcKind(id){const x=S.src[id];if(!x)return"syn";return x.kind==="cb"&&Date.now()-x.t>STALE_MS?"stale":x.kind}
function srcLabel(id,short){const k=srcKind(id),t=S.src[id]&&S.src[id].t;
 return k==="cb"?(short?"Coinbase":`Coinbase · ${hms(t)}`):k==="stale"?`<span class="amb">Stale Coinbase · ${hms(t)}</span>`:`<span class="amb">Synthetic prices</span>`}
async function loadMarket(){const k=S.coin+"|"+S.tf;try{const d=await j(`/api/market?coin=${S.coin}&tf=${S.tf}`);
 if(d.ok&&d.candles&&d.candles.length>20){S.candles[k]=d.candles;setSrc("c:"+k,"cb")}else throw 0}
 catch(e){if(!S.candles[k]){S.candles[k]=demoCandles(S.coin,S.tf);setSrc("c:"+k,"syn")}}   // an earlier Coinbase answer is kept and turns stale
 status();drawChart()}
async function loadTickers(){let got={};try{const d=await j("/api/tickers");if(d.ok)got=d.tickers||{}}catch(e){}
 for(const c of S.coins){if(got[c]){S.tick[c]=got[c];setSrc("t:"+c,"cb")}                       // fresh Coinbase values
  else if(!S.tick[c]||srcKind("t:"+c)==="syn"){S.tick[c]=demoTick(c);setSrc("t:"+c,"syn")}}       // missing: keep the old Coinbase card (turns stale) or show synthetic
 status();drawStrip()}
function chartKey(){const c=S.coin;return[c+"|"+S.tf,c+"|5m",c+"|1h"].find(k=>S.candles[k])}
function status(){const ids=["c:"+chartKey(),...S.coins.map(c=>"t:"+c)],kinds=ids.map(srcKind);
 const allCb=kinds.every(k=>k==="cb"),allSyn=kinds.every(k=>k==="syn");$("sdot").className="sdot"+(allCb?"":" amb");
 const newest=Math.max(...ids.map(i=>S.src[i]&&S.src[i].t||0));
 $("srcTxt").innerHTML=`<span class="src">Market data: </span>`+(allCb?`Coinbase · ${hms(newest)}`:allSyn?'<span class="amb">Synthetic prices</span>':kinds.every(k=>k==="stale")?`<span class="amb">Stale Coinbase · ${hms(newest)}</span>`:'<span class="amb">Mixed sources (see chart and each coin)</span>');
 $("csrc").innerHTML=srcLabel("c:"+chartKey())}
function price(coin){const cs=S.candles[coin+"|"+S.tf];if(coin===S.coin&&cs)return cs[cs.length-1][4];const t=S.tick[coin];return t?t.last:DEMO_PX[coin]}
function series(coin){return S.candles[coin+"|"+S.tf]||S.candles[coin+"|5m"]||S.candles[coin+"|1h"]||null}

// ---------- check colours come from real candle numbers; the decision itself is DEMO
function ema(a,n){const k=2/(n+1);let e=a[0];return a.map(v=>e=v*k+e*(1-k))}
function rsi(a,n=14){let g=0,l=0;for(let i=a.length-n;i<a.length;i++){const d=a[i]-a[i-1];d>0?g+=d:l-=d}return l===0?100:100-100/(1+g/l)}
function readings(coin){const cs=series(coin),t=S.tick[coin]||{};if(!cs||cs.length<30)return CHECKS.map(c=>{const ok=Math.random()>.4;return{ok,why:c+(ok?" ok":" weak")}});
 const cl=cs.map(r=>r[4]),e21=ema(cl,21),last=cl[cl.length-1],R=rsi(cl),above=last>e21[e21.length-1];
 const vol=cs.slice(-20).map(r=>r[5]),vAvg=vol.reduce((a,b)=>a+b,0)/vol.length,atr=cs.slice(-14).reduce((a,r)=>a+(r[2]-r[3]),0)/14/last*100;
 const pos=t.high>t.low?(t.last-t.low)/(t.high-t.low):.5;
 return[[above||R<35,above?"price above 21-EMA":R<35?`oversold, RSI ${R.toFixed(0)}`:"price below 21-EMA"],[R>30&&R<72,`RSI ${R.toFixed(0)}`],
  [cs[cs.length-1][5]>vAvg*.8,`volume ${(cs[cs.length-1][5]/vAvg).toFixed(1)}× avg`],[t.balance!=null&&t.balance>48,t.balance!=null?`bids ${t.balance.toFixed(0)}% of book`:"order book unavailable"],
  [pos>.03&&pos<.97,`${(pos*100).toFixed(0)}% of 24h range`],[atr<1.2,`range ${atr.toFixed(2)}% a bar`]].map(([ok,why])=>({ok:ok&&Math.random()>.08,why}))}

const STEP=.32,LEAD=.25;   // reduced motion keeps the same steps, shown as still states (no pulse, no frame loop)
let step=null;
function startScan(){const bot=BOTS[S.scans%BOTS.length];const coin=Math.random()<.5?S.coin:S.coins[Math.floor(Math.random()*4)];
 step={bot,coin,res:readings(coin),t0:performance.now(),done:false};$("vCoin").textContent=`${bot.n} → ${coin}`;
 const v=$("verdict");v.className="vtag CHECKING";v.textContent="CHECKING";$("vWho").textContent="";$("vWhy").textContent=`${bot.n} is reading ${coin}`}
function openPos(bot,coin,px,now){const size=Math.round(bot.cash*.2);bot.pos[coin]={coin,bot:bot.n,c:bot.c,entry:px,stop:px*.994,t:now,size};S.last=bot.pos[coin]}
function finishScan(){const{bot,coin,res}=step;step.done=true;S.scans++;res.forEach((r,i)=>S.checkStats[i][r.ok?0:1]++);
 const passed=res.filter(r=>r.ok).length,px=price(coin),now=Date.now(),open=bot.pos[coin];let act,why,pnl=null;
 if(open){const mv=(px/open.entry-1)*100;if(px<=open.stop){act="STOP";why=`stop hit ${pct(mv)}`}else if(mv>=0.4||passed<=2){act="SELL";why=mv>=0.4?"took profit":"checks turned"}
  if(act){pnl=open.size*(px/open.entry-1);bot.cash+=pnl;delete bot.pos[coin];Object.assign(open,{exit:px,exitT:now,pnl});S.trades.unshift(open)}
  else{act="SKIP";why=`holding ${coin} ${pct(mv)}`}}
 else if(passed>=4){act="BUY";why=res.filter(r=>r.ok).slice(0,2).map(r=>r.why).join(" · ");openPos(bot,coin,px,now)}
 else{act="SKIP";const f=res.find(r=>!r.ok);why=f?f.why:"no setup"}
 act==="BUY"?S.pass++:act==="SKIP"&&S.block++;
 S.log.unshift({t:now,act,coin,bot:bot.n,why,pnl});S.log.length=Math.min(S.log.length,40);
 const v=$("verdict");v.className="vtag "+act;v.textContent=act;$("vWho").textContent=`${bot.n} · ${coin}`;$("vWhy").textContent=why;renderSide();drawChart();if(CALM)drawWheel(performance.now())}
function renderSide(){$("sScans").textContent=S.scans;$("sPB").textContent=`${S.pass} / ${S.block}`;
 const active=step&&!step.done?Math.floor(Math.max(0,(performance.now()-step.t0)/1000-LEAD)/(STEP||1)):-1;
 $("checkBars").innerHTML=CHECKS.map((c,i)=>{const[p,f]=S.checkStats[i],n=p+f||1;return`<div class="row${i===active?" on":""}"><span>${c}</span><div class="bar"><i style="width:${p/n*100}%"></i></div><span class="num dim" style="text-align:right">${p}/${p+f}</span></div>`}).join("");
 $("log").innerHTML=S.log.map(e=>`<div class="e"><span class="t num">${hhmm(e.t)}</span><span class="tag ${e.act}">${e.act}</span><b>${e.coin}</b><span class="dim">${e.bot} · ${e.why}</span><span class="num ${e.pnl==null?"":e.pnl>=0?"up":"dn"}">${e.pnl==null?"":sgn(e.pnl)}</span></div>`).join("");
 $("logSum").textContent=S.log.length?`${S.log[0].act} ${S.log[0].coin} · ${hhmm(S.log[0].t)}`:"newest first";
 const opens=BOTS.flatMap(b=>Object.values(b.pos)),rows=[...opens.sort((a,b)=>b.t-a.t),...S.trades].slice(0,8);
 $("ent").innerHTML=rows.map(r=>{const px=r.exit??price(r.coin),mv=(px/r.entry-1)*100,res=r.pnl??r.size*(px/r.entry-1);
  return`<tr><td class="num">${hhmm(r.t)}</td><td><b>${r.coin}</b></td><td style="color:${r.c}">${r.bot}</td><td class="n num">${fmt(r.entry)}</td><td class="n num ${mv>=0?"up":"dn"}">${pct(mv)}</td><td class="n num ${res>=0?"up":"dn"}">${r.exit?"":"open "}${sgn(res)}</td></tr>`}).join("")||`<tr><td colspan=6 class="dim">no entries yet</td></tr>`;
 $("entSum").textContent=`${opens.length} open · ${S.trades.length} closed`;
 const wins=S.trades.filter(t=>t.pnl>0).length;$("wWin").textContent=S.trades.length?Math.round(wins/S.trades.length*100)+"%":"–";
 let total=0;for(const b of BOTS){total+=b.cash;for(const p of Object.values(b.pos))total+=p.size*(price(p.coin)/p.entry-1)}
 const bv=$("bal");bv.textContent=usd(total);bv.className="v "+(total>=80000?"up":"dn");
 const L=S.last;if(L){const px=L.exit??price(L.coin),mv=(px/L.entry-1)*100,res=L.pnl??L.size*(px/L.entry-1);$("pCoin").textContent=L.coin+(L.exit?" (closed)":"");
  $("pBot").textContent=L.bot;$("pEntry").textContent=fmt(L.entry);$("pNow").textContent=`${fmt(px)} (${pct(mv)})`;const p=$("pPnl");p.textContent=sgn(res);p.style.color=res>=0?"var(--up)":"var(--dn)"}}

// ---------- compact signal wheel: still ring; only the active check moves, and it settles at the verdict
function drawWheel(now){const[x,W,H]=fit($("wheel"));x.clearRect(0,0,W,H);const cx=W/2,cy=H/2,R=Math.min(W,H)/2-26,s=step,el=s?(now-s.t0)/1000:0;
 x.strokeStyle="#293341";x.lineWidth=1;x.beginPath();x.arc(cx,cy,R,0,7);x.stroke();x.beginPath();x.arc(cx,cy,R*.55,0,7);x.stroke();
 const done=s&&(s.done||el>LEAD+CHECKS.length*STEP);
 BOTS.forEach(b=>{const a=-Math.PI/2+b.i/8*Math.PI*2,px=cx+Math.cos(a)*R,py=cy+Math.sin(a)*R,on=s&&s.bot===b;
  if(on){x.strokeStyle=b.c;x.globalAlpha=.6;x.beginPath();x.moveTo(px,py);x.lineTo(cx,cy);x.stroke();x.globalAlpha=1}
  x.fillStyle=on?b.c:"#151B23";x.strokeStyle=b.c;x.lineWidth=1.5;x.beginPath();x.arc(px,py,on?8:6,0,7);x.fill();x.stroke();
  x.fillStyle=on?"#E6EDF3":"#8B98A9";x.font=`${on?600:400} 10px system-ui,sans-serif`;x.textAlign=px<cx-4?"right":px>cx+4?"left":"center";x.textBaseline="middle";
  x.fillText(b.n,px+(px<cx-4?-12:px>cx+4?12:0),py+(Math.abs(px-cx)<4?(py<cy?-14:14):0))});
 CHECKS.forEach((c,i)=>{const a=-Math.PI/2+i/CHECKS.length*Math.PI*2,r=R*.55,px=cx+Math.cos(a)*r,py=cy+Math.sin(a)*r;
  let col="#3A4656",rad=5;if(s){const t0=LEAD+i*STEP;if(done||el>t0+STEP)col=s.res[i].ok?"#3DDC97":"#FF6B6B";else if(el>=t0){col="#F2B84B";rad=CALM?6.5:5+1.5*Math.sin((el-t0)/STEP*Math.PI)}}
  x.fillStyle=col;x.beginPath();x.arc(px,py,rad,0,7);x.fill()});
 x.fillStyle="#E6EDF3";x.font="600 14px ui-monospace,monospace";x.textAlign="center";x.textBaseline="middle";x.fillText(s?s.coin:"",cx,cy-6);
 const act=done&&S.log[0]?S.log[0].act:"";x.fillStyle=!done?"#F2B84B":act==="BUY"?"#3DDC97":act==="SELL"||act==="STOP"?"#FF6B6B":"#8B98A9";x.font=`${done?600:400} 10px system-ui,sans-serif`;const ai=Math.min(CHECKS.length-1,Math.floor(Math.max(0,el-LEAD)/(STEP||1)));
 x.fillText(!s?"":done?act:CHECKS[ai].toLowerCase(),cx,cy+10)}

// ---------- chart: lines stay at their exact price; colliding labels merge into one counted marker
function drawChart(){const cv=$("chart"),cs=series(S.coin);if(!cs)return;const[x,W,H]=fit(cv);x.clearRect(0,0,W,H);S.markers=[];
 x.font="11px ui-monospace,monospace";const pw=Math.max(...cs.slice(-300).flatMap(r=>[x.measureText(fmt(r[2])).width,x.measureText(fmt(r[3])).width]));
 const pad=Math.ceil(pw)+14,n=Math.min(cs.length,Math.max(40,Math.floor((W-pad)/(W<500?5:7)))),d=cs.slice(-n),ch=H*.8,vh=H*.13;
 const cl=cs.map(r=>r[4]),e9=ema(cl,9).slice(-n),e21=ema(cl,21).slice(-n),opens=BOTS.map(b=>b.pos[S.coin]).filter(Boolean);
 let hi=Math.max(...d.map(r=>r[2]),...opens.map(p=>p.entry)),lo=Math.min(...d.map(r=>r[3]),...opens.map(p=>p.stop));const m=(hi-lo)*.06||1;hi+=m;lo-=m;
 const Y=v=>6+(hi-v)/(hi-lo)*(ch-6),bw=(W-pad)/n,X=i=>i*bw+bw/2,vmax=Math.max(...d.map(r=>r[5]))||1;
 x.font="11px ui-monospace,monospace";x.textBaseline="middle";x.textAlign="left";
 for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4,y=Y(v);x.strokeStyle="#1F2833";x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(W-pad,y);x.stroke();x.fillStyle="#5C6878";x.fillText(fmt(v),W-pad+6,y)}
 d.forEach((r,i)=>{const col=r[4]>=r[1]?"#3DDC97":"#FF6B6B";x.strokeStyle=col;x.fillStyle=col;x.beginPath();x.moveTo(X(i),Y(r[2]));x.lineTo(X(i),Y(r[3]));x.stroke();
  const y1=Y(Math.max(r[1],r[4])),y2=Y(Math.min(r[1],r[4]));x.fillRect(X(i)-bw*.33,y1,Math.max(1,bw*.66),Math.max(1,y2-y1));
  x.globalAlpha=.35;const h=r[5]/vmax*vh;x.fillRect(X(i)-bw*.33,H-h-16,Math.max(1,bw*.66),h);x.globalAlpha=1});
 [[e9,"#F2B84B"],[e21,"#8FA3FF"]].forEach(([e,c])=>{x.strokeStyle=c;x.lineWidth=1.2;x.beginPath();e.forEach((v,i)=>i?x.lineTo(X(i),Y(v)):x.moveTo(X(i),Y(v)));x.stroke()});x.lineWidth=1;
 // exact-price lines
 const lines=[];for(const p of opens){lines.push({y:Y(p.entry),price:p.entry,kind:"entry",bot:p.bot,c:p.c});lines.push({y:Y(p.stop),price:p.stop,kind:"stop",bot:p.bot,c:"#FF6B6B"})}
 for(const l of lines){x.setLineDash(l.kind==="entry"?[4,4]:[2,4]);x.strokeStyle=l.kind==="entry"?l.c:"#FF6B6B99";x.beginPath();x.moveTo(0,l.y);x.lineTo(W-pad,l.y);x.stroke()}x.setLineDash([]);
 // labels: group anything closer than 16px, one marker per group
 lines.sort((a,b)=>a.y-b.y);const groups=[];for(const l of lines){const g=groups[groups.length-1];if(g&&l.y-g[g.length-1].y<16)g.push(l);else groups.push([l])}
 placeMarks(groups.map(g=>({y:g.reduce((a,l)=>a+l.y,0)/g.length,items:g})));
 // buy / exit tags on the candles (DEMO)
 const t0=d[0][0]*1000,sec=d.length>1?(d[1][0]-d[0][0])*1000:3e5,idx=t=>Math.min(n-1,Math.max(0,Math.round((t-t0)/sec)));
 const tri=(i,v,c,below)=>{const px=X(i),py=Y(v)+(below?7:-7);x.fillStyle=c;x.beginPath();x.moveTo(px,py);x.lineTo(px-4,py+(below?7:-7));x.lineTo(px+4,py+(below?7:-7));x.fill()};
 for(const p of opens)if(p.t>=t0)tri(idx(p.t),p.entry,"#3DDC97",true);
 for(const tr of S.trades.filter(t=>t.coin===S.coin)){if(tr.t>=t0)tri(idx(tr.t),tr.entry,"#3DDC97",true);if(tr.exitT>=t0)tri(idx(tr.exitT),tr.exit,"#FF6B6B",false)}
 // last price
 const last=d[d.length-1][4],ly=Y(last),up=last>=d[d.length-1][1];x.fillStyle=up?"#3DDC97":"#FF6B6B";x.fillRect(W-pad+1,ly-9,pad-2,18);
 x.fillStyle="#0D1117";x.font="600 11px ui-monospace,monospace";x.textAlign="left";x.fillText(fmt(last),W-pad+5,ly+.5);
 x.fillStyle="#5C6878";x.font="11px ui-monospace,monospace";x.textAlign="center";const every=Math.ceil(n/(W<500?4:7));for(let i=every;i<n;i+=every)x.fillText(hhmm(d[i][0]*1000),X(i),H-6);
 if(S.hover&&S.hover.x<W-pad){const i=Math.max(0,Math.min(n-1,Math.floor(S.hover.x/bw))),r=d[i];x.strokeStyle="#ffffff26";x.beginPath();x.moveTo(X(i),0);x.lineTo(X(i),H-18);x.stroke();
  x.textAlign="right";x.fillStyle="#8B98A9";x.fillText(`${hhmm(r[0]*1000)}  O ${fmt(r[1])}  H ${fmt(r[2])}  L ${fmt(r[3])}  C ${fmt(r[4])}`,W-pad-6,12)}
 const t=S.tick[S.coin];$("pair").textContent=S.coin+"/USD";$("cpx").textContent=fmt(last);
 const cg=$("cchg");if(t){cg.textContent=pct(t.change)+" 24h";cg.className="num "+(t.change>=0?"up":"dn")}}
// each label (or merged group) is a real button: focus, tap, click or hover lists bot, line type and price
function lineTxt(l){return`${l.bot} ${l.kind}`}
function placeMarks(gs){const box=$("marks"),keep=new Set();S.markers=gs;
 for(const g of gs){const key=g.items.map(l=>l.bot+l.kind).join("|");keep.add(key);let b=[...box.children].find(e=>e.dataset.key===key);
  if(!b){b=document.createElement("button");b.className="mk";b.dataset.key=key;b.type="button";
   ["focus","mouseenter","click"].forEach(ev=>b.addEventListener(ev,()=>showTip(b)));["blur","mouseleave"].forEach(ev=>b.addEventListener(ev,()=>{if(document.activeElement!==b)hideTip()}));box.appendChild(b)}
  const one=g.items.length===1,l0=g.items[0],col=one?(l0.kind==="entry"?l0.c:"#FF6B6B"):"#8B98A9";
  b.textContent=one?lineTxt(l0):`${g.items.length} lines`;b.style.top=(g.y-9)+"px";b.style.borderColor=col;b.style.color=one?col:"#E6EDF3";b._items=g.items;
  b.setAttribute("aria-label",(one?"":g.items.length+" lines: ")+g.items.map(l=>`${lineTxt(l)} ${fmt(l.price)}`).join(", ")+" (demo)")}
 for(const e of [...box.children])if(!keep.has(e.dataset.key))box.removeChild(e);
 const open=document.activeElement&&document.activeElement.parentNode===box?document.activeElement:null;if(open)showTip(open)}
function showTip(b){const tip=$("tip"),wrap=b.parentNode.parentNode;
 tip.innerHTML=b._items.map(l=>`<div><span style="color:${l.kind==="entry"?l.c:"#FF6B6B"}">${l.bot}</span> ${l.kind} <b>${fmt(l.price)}</b></div>`).join("")+'<div class="dim" style="font-size:10px;margin-top:2px">DEMO</div>';
 tip.style.display="block";const top=b.offsetTop,maxTop=wrap.clientHeight-tip.offsetHeight-4;
 tip.style.left=(b.offsetLeft+b.offsetWidth+6)+"px";tip.style.top=Math.max(4,Math.min(top,maxTop))+"px"}
function hideTip(){$("tip").style.display="none"}
const cv=$("chart");
cv.addEventListener("mousemove",e=>{S.hover={x:e.offsetX};drawChart()});
cv.addEventListener("mouseleave",()=>{S.hover=null;drawChart()});

// ---------- coin strip
function buildStrip(){$("strip").innerHTML=S.coins.map(c=>`<div class="cc" id="cc_${c}" onclick="pick('${c}')"><span class="sym">${c}</span><span class="p" id="px_${c}">–</span><span class="c" id="ch_${c}"></span><canvas class="spk" id="sp_${c}"></canvas>
 <div class="m"><span id="rg_${c}"></span><span id="vo_${c}"></span><span class="sr" id="sr_${c}"></span></div></div>`).join("");
 $("ctabs").innerHTML=S.coins.map(c=>`<button id="ct_${c}" onclick="pick('${c}')">${c}</button>`).join("");
 $("tfs").innerHTML=["1m","5m","15m","1h"].map(t=>`<button id="tf_${t}" onclick="pickTf('${t}')">${t}</button>`).join("")}
function drawStrip(){for(const c of S.coins){const t=S.tick[c];if(!t)continue;$("cc_"+c).className="cc"+(c===S.coin?" on":"");$("px_"+c).textContent=fmt(t.last);
 const ch=$("ch_"+c);ch.textContent=pct(t.change);ch.className="c "+(t.change>=0?"up":"dn");
 const rd=t.last>=100?0:2;$("rg_"+c).textContent=`${fmt(t.low,rd)}–${fmt(t.high,rd)}`;$("vo_"+c).textContent="$"+big(t.volume);
 const det=t.balance!=null?`spread ${t.spread!=null?t.spread.toFixed(3)+"%":"–"} · bids ${t.balance.toFixed(0)}% / asks ${(100-t.balance).toFixed(0)}% (±0.5%)`:"Order book unavailable";   // never a made-up 50/50
 const k=srcKind("t:"+c),src=k==="cb"?"Coinbase":k==="stale"?"Stale Coinbase":"Synthetic prices";
 $("sr_"+c).innerHTML=k==="cb"?"Coinbase":k==="stale"?'<span class="amb">Stale</span>':'<span class="amb">Synthetic</span>';
 $("cc_"+c).title=`${c} ${fmt(t.last)} · 24h ${fmt(t.low)}–${fmt(t.high)} · vol $${big(t.volume)} · ${det} · ${src}`;if(c===S.coin)$("cdet").textContent=`${det}${k===srcKind("c:"+chartKey())?"":" · book & 24h: "+src}`;
 spark($("sp_"+c),t.spark,t.change>=0?"#3DDC97":"#FF6B6B")}
 S.coins.forEach(c=>$("ct_"+c).className=c===S.coin?"on":"");["1m","5m","15m","1h"].forEach(t=>$("tf_"+t).className=t===S.tf?"on":"")}
function spark(c,data,col){const[x,W,H]=fit(c);x.clearRect(0,0,W,H);if(!data||data.length<2)return;const hi=Math.max(...data),lo=Math.min(...data),r=hi-lo||1;
 x.strokeStyle=col;x.lineWidth=1.3;x.beginPath();data.forEach((v,i)=>{const px=i/(data.length-1)*W,py=2+(hi-v)/r*(H-4);i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
function pick(c){S.coin=c;drawStrip();loadMarket()}function pickTf(t){S.tf=t;drawStrip();loadMarket()}

// ?stack=N[&edge=top|bottom] : test view with N bots entered at (almost) the same price on the shown coin (made-up, DEMO)
function stackTest(nb,edge){const cs=series(S.coin).slice(-120),now=Date.now()-6e5;
 const px=edge==="top"?Math.max(...cs.map(r=>r[2])):edge==="bottom"?Math.min(...cs.map(r=>r[3])):price(S.coin);for(let i=0;i<nb;i++)openPos(BOTS[i],S.coin,px*(1+i*.00004),now)}

function loop(now){drawWheel(now);if(step&&!step.done&&(now-step.t0)/1000>LEAD+CHECKS.length*STEP+.3)finishScan();if(step&&!step.done)renderSide();CALM?setTimeout(()=>requestAnimationFrame(loop),STEP*1000/2):requestAnimationFrame(loop)}
async function boot(){buildStrip();if(matchMedia("(max-width:900px)").matches)$("logbox").open=false;
 for(const c of S.coins)S.candles[c+"|1h"]=S.candles[c+"|1h"]||demoCandles(c,"1h");
 await Promise.all([loadMarket(),loadTickers()]);if(P.get("stack"))stackTest(Math.min(8,+P.get("stack")||4),P.get("edge"));
 renderSide();startScan();requestAnimationFrame(loop);
 setInterval(()=>{if(!step||step.done)startScan()},3200);setInterval(loadMarket,15000);setInterval(loadTickers,10000);
 setInterval(()=>{wiggle();drawChart();drawStrip();status();renderSide()},2000)}
window.addEventListener("resize",()=>{drawChart();drawWheel(performance.now())});boot();
</script></body></html>
"""

if __name__ == "__main__":
    main()
