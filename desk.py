"""desk.py - the Trading Desk: a modern, view-only screen with live charts for the coins the terminal follows.

    python desk.py            # opens http://localhost:8780 with live public prices from Coinbase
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

PORT = 8780                                        # outside the terminal's 8765+ range and the phone view's 8766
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
:root{--bg:#05090a;--panel:#0a1213;--line:#16302a;--dim:#5d7a72;--txt:#d8ece6;--g:#3ef08a;--g2:#1fbf6a;--r:#ff4d6d;
--y:#ffd24d;--b:#4d8bff;--mono:ui-monospace,"SF Mono","Cascadia Mono",Consolas,monospace}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.35 system-ui,-apple-system,"Segoe UI",sans-serif}
body{background:radial-gradient(1200px 600px at 50% -10%,#0d2a22 0,transparent 60%),var(--bg);min-height:100vh}
.wrap{max-width:1500px;margin:0 auto;padding:14px 16px 120px}
header{display:flex;align-items:center;gap:14px;margin-bottom:12px}
.logo{width:46px;height:46px;border-radius:12px;background:radial-gradient(circle at 35% 30%,#7dffb5,#0c7a45 60%,#04281a);box-shadow:0 0 24px #3ef08a55}
h1{margin:0;font-size:24px;letter-spacing:-.5px}h1 span{color:var(--g)}
.sub{font:11px var(--mono);color:var(--dim)}.sub b{color:var(--g)}
.pill{display:inline-block;padding:2px 8px;border-radius:99px;font:600 10px var(--mono);letter-spacing:.5px}
.pill.demo{background:#3a2c05;color:var(--y);border:1px solid #6a5310}.pill.live{background:#0c2a1b;color:var(--g);border:1px solid #1d5a3a}
.bal{margin-left:auto;text-align:right}.bal .k{font:10px var(--mono);color:var(--dim);letter-spacing:1px}
.bal .v{font:700 34px var(--mono);color:var(--g);text-shadow:0 0 18px #3ef08a55}.bal .v.neg{color:var(--r)}
.grid{display:grid;gap:12px;grid-template-columns:330px 1fr}
.panel{background:linear-gradient(180deg,#0b1617,#081011);border:1px solid var(--line);border-radius:14px;padding:12px;position:relative;overflow:hidden}
.ptitle{font:600 11px var(--mono);letter-spacing:1.5px;color:#8fb3a8;text-transform:uppercase;display:flex;gap:8px;align-items:center}
.ptitle .r{margin-left:auto;color:var(--dim);font-weight:400;letter-spacing:.5px;text-transform:none}
.dot{width:7px;height:7px;border-radius:50%;background:var(--g);box-shadow:0 0 8px var(--g);animation:bl 1.4s infinite}
@keyframes bl{50%{opacity:.3}}
#wheelP{grid-column:1/-1;display:grid;grid-template-columns:210px 1fr 260px;gap:10px;min-height:470px}
.stat{margin:10px 0}.stat .k{font:10px var(--mono);color:var(--dim);letter-spacing:1px;text-transform:uppercase}
.stat .v{font:600 22px var(--mono)}
.bars .row{display:flex;justify-content:space-between;font:11px var(--mono);margin-top:7px}
.bars .bar{height:3px;background:#12241f;border-radius:2px;margin-top:3px}.bars .bar i{display:block;height:100%;border-radius:2px;background:var(--g);transition:width .5s}
#wheel{width:100%;height:100%;min-height:440px;display:block}
.verdict{font:800 26px var(--mono);text-align:center;padding:10px;border-radius:10px;margin:8px 0;background:#0e1d1a;border:1px solid var(--line);transition:all .3s}
.verdict.buy{background:linear-gradient(180deg,#1aa860,#0b6a3a);color:#fff;box-shadow:0 0 24px #3ef08a55}
.verdict.skip{background:#2a0f16;color:var(--r);border-color:#5a1a28}
.verdict.sell{background:linear-gradient(180deg,#c43354,#7a1a2f);color:#fff}
.why{font:11px var(--mono);color:var(--dim);min-height:30px}
.pos{border:1px solid #6a5310;border-radius:10px;padding:10px;background:#120f04;margin-top:10px}
.pos .t{font:600 11px var(--mono);color:var(--y);letter-spacing:1px}.pos .n{font:700 22px var(--mono);margin:4px 0}
.kv{display:flex;justify-content:space-between;font:11px var(--mono);color:var(--dim);margin:3px 0}.kv b{color:var(--txt);font-weight:500}
.big{font:700 24px var(--mono)}.up{color:var(--g)}.dn{color:var(--r)}
.row2{display:grid;grid-template-columns:330px 1fr;gap:12px;margin-top:12px}
#radar{width:100%;aspect-ratio:1;display:block}
.chartHead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.chartHead .pair{font:700 17px var(--mono)}.chartHead .meta{font:11px var(--mono);color:var(--dim)}
.tabs{display:flex;gap:4px;margin-left:auto}.tabs button,.ctabs button{background:#0e1d1a;color:#8fb3a8;border:1px solid var(--line);border-radius:7px;font:600 11px var(--mono);padding:4px 9px;cursor:pointer}
.tabs button.on,.ctabs button.on{background:#123a2a;color:var(--g);border-color:#2a6a4a}
.ctabs{display:flex;gap:4px}
#chart{width:100%;height:390px;display:block;margin-top:6px;cursor:crosshair}
.row3{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}
.log{height:300px;overflow:hidden;font:12px var(--mono);margin-top:6px}
.log .e{display:grid;grid-template-columns:44px 46px 48px 1fr auto;gap:8px;padding:6px 2px;border-bottom:1px solid #0f1f1b;animation:in .4s}
@keyframes in{from{opacity:0;transform:translateY(-6px)}}
.log .e .why{min-height:0;color:#7d9a92}.tag{font-weight:700}.tag.BUY{color:var(--g)}.tag.SKIP{color:#55706a}.tag.SELL{color:var(--y)}.tag.STOP{color:var(--r)}
table{width:100%;border-collapse:collapse;font:12px var(--mono);margin-top:6px}th{font-weight:500;color:var(--dim);text-align:left;font-size:10px;letter-spacing:1px;padding:5px 4px;border-bottom:1px solid var(--line)}
td{padding:6px 4px;border-bottom:1px solid #0f1f1b}td.n,th.n{text-align:right}
.coinbar{position:fixed;left:0;right:0;bottom:0;background:#060c0dee;backdrop-filter:blur(10px);border-top:1px solid var(--line);z-index:5}
.coinbar .in{max-width:1500px;margin:0 auto;display:grid;grid-template-columns:repeat(4,1fr);gap:10px;padding:8px 16px}
.cc{border:1px solid var(--line);border-radius:12px;padding:8px 10px;cursor:pointer;background:#0a1415;display:grid;grid-template-columns:1fr 90px;gap:2px 8px}
.cc.on{border-color:#2a8a5a;box-shadow:0 0 0 1px #2a8a5a inset,0 0 18px #3ef08a22}
.cc .nm{font:700 13px var(--mono)}.cc .nm small{color:var(--dim);font-weight:400}.cc .px{font:700 17px var(--mono)}
.cc canvas{grid-row:1/3;grid-column:2;width:90px;height:38px}
.cc .ln{grid-column:1/-1;display:flex;justify-content:space-between;font:10px var(--mono);color:var(--dim)}
.rng{grid-column:1/-1;height:4px;background:#13241f;border-radius:2px;position:relative;margin:3px 0}.rng i{position:absolute;top:-2px;width:3px;height:8px;background:var(--txt);border-radius:1px}
.bal2{grid-column:1/-1;height:4px;border-radius:2px;background:var(--r);overflow:hidden}.bal2 i{display:block;height:100%;background:var(--g)}
.note{font:11px var(--mono);color:var(--dim);margin-top:12px;text-align:center}
@media (max-width:1000px){.grid,.row2,.row3{grid-template-columns:1fr}#wheelP{grid-template-columns:1fr;min-height:0}
#wheelP .side{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}#wheelP .side .bars{grid-column:1/-1}
#wheel{min-height:360px;height:360px}.coinbar .in{grid-template-columns:repeat(2,1fr);padding:6px 8px;gap:6px}
.cc{grid-template-columns:1fr 64px;padding:6px 8px}.cc canvas{width:64px;height:30px}.cc .px{font-size:14px}
.bal .v{font-size:24px}h1{font-size:19px}.wrap{padding:10px 10px 10px}.coinbar{position:static;border-top:0;background:none}#radarP{display:none}.stat .v{font-size:18px}}
</style></head><body><div class="wrap">
<header><div class="logo"></div><div><h1>Trading <span>Desk</span></h1>
<div class="sub"><span id="clock"></span> · BTC ETH SOL ZEC · paper · <span id="mode" class="pill demo">DEMO</span></div></div>
<div class="bal"><div class="k">DEMO BALANCE · 8 BOTS</div><div class="v" id="bal">$80,000.00</div><div class="sub" id="balsub"></div></div></header>

<div class="grid"><div class="panel" id="wheelP">
 <div class="side">
  <div class="ptitle" style="grid-column:1/-1">Signal wheel · 8 bots</div>
  <div class="stat"><div class="k">Scans</div><div class="v" id="sScans">0</div></div>
  <div class="stat"><div class="k">Checks / min</div><div class="v" id="sRate">0</div></div>
  <div class="stat"><div class="k">Passed</div><div class="v up" id="sPass">0</div></div>
  <div class="stat"><div class="k">Blocked</div><div class="v dn" id="sBlock">0</div></div>
  <div class="stat"><div class="k">Agreement</div><div class="v" style="color:var(--y)" id="sCons">0.00</div></div>
  <div class="bars" id="checkBars"></div>
 </div>
 <canvas id="wheel"></canvas>
 <div class="side2">
  <div class="ptitle"><span class="dot"></span>Wheel verdict<span class="r" id="vCoin"></span></div>
  <div class="verdict" id="verdict">…</div><div class="why" id="vWhy">warming up</div>
  <div class="pos" id="posBox"><div class="t">LAST POSITION</div><div class="n" id="pCoin">–</div>
   <div class="kv">Bot<b id="pBot">–</b></div><div class="kv">Size<b id="pSize">–</b></div>
   <div class="kv">Entry<b id="pEntry">–</b></div><div class="kv">Now<b id="pNow">–</b></div>
   <div class="big" id="pPnl">–</div></div>
  <div class="kv" style="margin-top:10px">Win rate<b id="wWin">–</b></div>
  <div class="kv">Best trade<b id="wBest">–</b></div><div class="kv">Trades<b id="wTrades">0</b></div>
 </div>
</div></div>

<div class="row2"><div class="panel" id="radarP"><div class="ptitle">Coin radar<span class="r">sweep</span></div><canvas id="radar"></canvas></div>
<div class="panel"><div class="chartHead"><span class="pair" id="pair">BTC/USD</span><span class="meta" id="cmeta"></span>
 <div class="ctabs" id="ctabs"></div><div class="tabs" id="tfs"></div></div><canvas id="chart"></canvas></div></div>

<div class="row3"><div class="panel"><div class="ptitle"><span class="dot"></span>Bot log<span class="r">newest first</span></div><div class="log" id="log"></div></div>
<div class="panel"><div class="ptitle">Entries<span class="r" id="entSum"></span></div>
<table><thead><tr><th>Time</th><th>Coin</th><th>Bot</th><th class="n">Entry</th><th class="n">Move</th><th class="n">Result</th></tr></thead><tbody id="ent"></tbody></table></div></div>
<div class="note">Prices, charts and the coin bars below are real public Coinbase data when the LIVE badge shows.
The wheel, log, entries and balance are an animation (DEMO): they are not the bots' real decisions or trades.</div>
</div>
<div class="coinbar"><div class="in" id="coinbar"></div></div>
<script>
const $=id=>document.getElementById(id);
const BOTS=[["VWAP","#4d8bff"],["PROJECT","#ffd24d"],["SMART","#3ef08a"],["BE","#29d3e6"],["TREND","#b06bff"],["FLOOR","#ff8a3d"],["LEARN","#ff4dd2"],["AMD","#ff4d6d"]]
 .map(([n,c],i)=>({n,c,i,pnl:0,cash:10000,pos:{}}));
const CHECKS=["Trend","Momentum","Volume","Order book","Range","Volatility"],SHORT=["TREND","RSI","VOL","BOOK","RANGE","ATR"];
const DEMO_PX={BTC:90000,ETH:3200,SOL:140,ZEC:420};
const S={coin:"BTC",tf:"5m",coins:["BTC","ETH","SOL","ZEC"],names:{BTC:"Bitcoin",ETH:"Ethereum",SOL:"Solana",ZEC:"Zcash"},
 candles:{},tick:{},live:{mkt:false,tick:false},demo:false,scans:0,pass:0,block:0,stamps:[],checkStats:CHECKS.map(()=>[0,0]),
 log:[],trades:[],last:null,active:null,blips:[],hover:null};
const fmt=(v,d)=>{if(v==null||isNaN(v))return"–";d=d??(v>=1000?2:v>=10?2:4);return v.toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d})};
const usd=v=>(v<0?"-$":"$")+fmt(Math.abs(v),2);
const sgn=v=>(v>=0?"+":"")+fmt(v,2);
const big=v=>v>=1e9?(v/1e9).toFixed(2)+"B":v>=1e6?(v/1e6).toFixed(1)+"M":v>=1e3?(v/1e3).toFixed(0)+"K":fmt(v,0);
const hhmm=t=>new Date(t).toTimeString().slice(0,5);
function fit(c){const r=c.getBoundingClientRect(),d=window.devicePixelRatio||1;if(c.width!==Math.round(r.width*d)||c.height!==Math.round(r.height*d)){c.width=Math.round(r.width*d);c.height=Math.round(r.height*d)}const x=c.getContext("2d");x.setTransform(d,0,0,d,0,0);return[x,r.width,r.height]}

// ---------- made-up prices (used when the exchange can't be reached, or with --demo)
function demoCandles(coin,tf){const sec={"1m":60,"5m":300,"15m":900,"1h":3600}[tf];let p=DEMO_PX[coin],out=[];let seed=coin.charCodeAt(0)*31+sec;
 const rnd=()=>{seed=(seed*16807)%2147483647;return seed/2147483647};const now=Math.floor(Date.now()/1000/sec)*sec;let drift=0;
 for(let i=199;i>=0;i--){if(i%40===0)drift=(rnd()-.5)*.0012;const o=p,c=o*(1+drift+(rnd()-.5)*.006*Math.sqrt(sec/300));
  const h=Math.max(o,c)*(1+rnd()*.002),l=Math.min(o,c)*(1-rnd()*.002);out.push([now-i*sec,o,h,l,c,(.4+rnd())*1000/p*1e3]);p=c}const k=DEMO_PX[coin]/p;return out.map(r=>[r[0],r[1]*k,r[2]*k,r[3]*k,r[4]*k,r[5]/k])}
function demoTick(coin){const cs=S.candles[coin+"|1h"]||demoCandles(coin,"1h");const last=cs[cs.length-1][4],o=cs[Math.max(0,cs.length-25)][1];
 const day=cs.slice(-24);return{coin,last,open:o,change:(last/o-1)*100,high:Math.max(...day.map(r=>r[2])),low:Math.min(...day.map(r=>r[3])),
 volume:day.reduce((a,r)=>a+r[5]*r[4],0),spread:.01,balance:50+18*Math.sin(Date.now()/9e4+S.coins.indexOf(coin)*1.9),spark:day.map(r=>r[4])}}
function wiggle(){const f={};for(const c of S.coins)f[c]=1+(Math.random()-.5)*.0012;   // same move for every timeframe of a coin
 for(const k in S.candles){const cs=S.candles[k],b=cs[cs.length-1],c=b[4]*f[k.split("|")[0]];b[4]=c;b[2]=Math.max(b[2],c);b[3]=Math.min(b[3],c)}
 for(const c of S.coins)if(!S.live.tick)S.tick[c]=demoTick(c)}

// ---------- data
async function j(u){const r=await fetch(u,{cache:"no-store"});return r.json()}
async function loadMarket(){const k=S.coin+"|"+S.tf;try{const d=await j(`/api/market?coin=${S.coin}&tf=${S.tf}`);
 if(d.ok&&d.candles&&d.candles.length>20){S.candles[k]=d.candles;S.live.mkt=true}else throw 0}
 catch(e){S.live.mkt=false;if(!S.candles[k])S.candles[k]=demoCandles(S.coin,S.tf)}badge();drawChart()}
async function loadTickers(){try{const d=await j("/api/tickers");if(d.ok){for(const c in d.tickers)S.tick[c]=d.tickers[c];S.live.tick=true}else throw 0}
 catch(e){S.live.tick=false}for(const c of S.coins)if(!S.live.tick||!S.tick[c])S.tick[c]=demoTick(c);badge();drawCoinbar()}
function badge(){const live=S.live.mkt||S.live.tick;const m=$("mode");m.className="pill "+(live?"live":"demo");m.textContent=live?"LIVE PRICES · DEMO BOTS":"DEMO";}
function price(coin){const t=S.tick[coin];if(coin===S.coin){const cs=S.candles[S.coin+"|"+S.tf];if(cs)return cs[cs.length-1][4]}return t?t.last:DEMO_PX[coin]}
function series(coin){return S.candles[coin+"|"+S.tf]||S.candles[coin+"|5m"]||S.candles[coin+"|1h"]||null}

// ---------- indicators (real numbers from the candles, used to colour the checks)
function ema(a,n){const k=2/(n+1);let e=a[0];return a.map(v=>e=v*k+e*(1-k))}
function rsi(a,n=14){let g=0,l=0;for(let i=a.length-n;i<a.length;i++){const d=a[i]-a[i-1];d>0?g+=d:l-=d}return l===0?100:100-100/(1+g/l)}
function readings(coin){const cs=series(coin);const t=S.tick[coin]||{};if(!cs||cs.length<30)return CHECKS.map(c=>{const ok=Math.random()>.4;return{ok,why:c.toLowerCase()+(ok?" ok":" weak")}})
 const cl=cs.map(r=>r[4]),e21=ema(cl,21),last=cl[cl.length-1],R=rsi(cl);
 const vol=cs.slice(-20).map(r=>r[5]),vAvg=vol.reduce((a,b)=>a+b,0)/vol.length;
 const atr=cs.slice(-14).reduce((a,r)=>a+(r[2]-r[3]),0)/14/last*100;
 const pos=t.high>t.low?(t.last-t.low)/(t.high-t.low):.5;
 const above=last>e21[e21.length-1];
 return[[above||R<35,above?"price above 21-EMA":R<35?`oversold, RSI ${R.toFixed(0)}`:"price below 21-EMA"],[R>30&&R<72,`RSI ${R.toFixed(0)}`],
  [cs[cs.length-1][5]>vAvg*.8,`volume ${(cs[cs.length-1][5]/vAvg).toFixed(1)}x avg`],[(t.balance??50)>48,`bids ${(t.balance??50).toFixed(0)}% of book`],
  [pos>.03&&pos<.97,`${(pos*100).toFixed(0)}% of 24h range`],[atr<1.2,`range ${atr.toFixed(2)}%/bar`]].map(([ok,why])=>({ok:ok&&Math.random()>.08,why}))}

// ---------- the wheel animation: one bot at a time checks one coin
let step=null;
function startScan(){const bot=BOTS[S.scans%BOTS.length];const coin=Math.random()<.5?S.coin:S.coins[Math.floor(Math.random()*4)];
 step={bot,coin,res:readings(coin),t0:performance.now(),done:false};S.active=step;$("vCoin").textContent=bot.n+" → "+coin;
 $("verdict").className="verdict";$("verdict").textContent="CHECKING";$("vWhy").textContent=`${bot.n} is reading ${coin}…`}
function finishScan(){const{bot,coin,res}=step;step.done=true;S.scans++;S.stamps.push(Date.now());
 res.forEach((r,i)=>S.checkStats[i][r.ok?0:1]++);const passed=res.filter(r=>r.ok).length;const px=price(coin),now=Date.now();
 const open=bot.pos[coin];let act,why,pnl=null;
 if(open){const mv=(px/open.entry-1)*100;if(mv<=-0.6){act="STOP";why=`stop hit ${mv.toFixed(2)}%`}else if(mv>=0.4||passed<=2){act="SELL";why=mv>=0.4?"took profit":"checks turned"}
  if(act){pnl=open.size*(px/open.entry-1);bot.cash+=pnl;bot.pnl+=pnl;delete bot.pos[coin];open.exit=px;open.exitT=now;open.pnl=pnl;S.trades.unshift(open)}
  else{act="SKIP";why=`holding ${coin} ${mv>=0?"+":""}${mv.toFixed(2)}%`}}
 else if(passed>=4){act="BUY";why=res.filter(r=>r.ok).slice(0,2).map(r=>r.why).join(" · ");
  const size=Math.round(bot.cash*.2);bot.pos[coin]={coin,bot:bot.n,c:bot.c,entry:px,t:now,size};S.last=bot.pos[coin]}
 else{act="SKIP";const f=res.find(r=>!r.ok);why=f?f.why:"no setup"}
 if(act==="BUY")S.pass++;else if(act==="SKIP")S.block++;
 S.log.unshift({t:now,act,coin,bot:bot.n,why,pnl});S.log.length=Math.min(S.log.length,40);
 S.blips.push({coin,ang:bot.i/8*Math.PI*2,ok:act!=="SKIP",t:now});
 const v=$("verdict");v.className="verdict "+(act==="BUY"?"buy":act==="SKIP"?"skip":"sell");v.textContent=act==="SKIP"?"SKIP":act;
 $("vWhy").textContent=`${bot.n} · ${coin} · ${why}`;renderSide();drawChart()}
function renderSide(){$("sScans").textContent=S.scans;const cut=Date.now()-6e4;S.stamps=S.stamps.filter(t=>t>cut);
 $("sRate").textContent=S.stamps.length*CHECKS.length;$("sPass").textContent=S.pass;$("sBlock").textContent=S.block;
 const agree=S.active?S.active.res.filter(r=>r.ok).length/CHECKS.length:0;$("sCons").textContent=agree.toFixed(2);
 $("checkBars").innerHTML=CHECKS.map((c,i)=>{const[p,f]=S.checkStats[i],n=p+f||1;return`<div class="row"><span>${c}</span><span>${p}/${p+f}</span></div><div class="bar"><i style="width:${p/n*100}%"></i></div>`}).join("");
 $("log").innerHTML=S.log.map(e=>`<div class="e"><span style="color:var(--dim)">${hhmm(e.t)}</span><span class="tag ${e.act}">${e.act}</span><b>${e.coin}</b><span class="why">${e.bot} · ${e.why}</span><span class="${e.pnl==null?"":e.pnl>=0?"up":"dn"}">${e.pnl==null?"":sgn(e.pnl)}</span></div>`).join("");
 const opens=BOTS.flatMap(b=>Object.values(b.pos)),rows=[...opens,...S.trades].slice(0,9);
 $("ent").innerHTML=rows.map(r=>{const px=r.exit??price(r.coin),mv=(px/r.entry-1)*100,res=r.pnl??r.size*(px/r.entry-1);
  return`<tr><td>${hhmm(r.t)}</td><td><b>${r.coin}</b></td><td style="color:${r.c}">${r.bot}</td><td class="n">${fmt(r.entry)}</td><td class="n ${mv>=0?"up":"dn"}">${mv>=0?"+":""}${mv.toFixed(2)}%</td><td class="n ${res>=0?"up":"dn"}">${r.exit?sgn(res):"open "+sgn(res)}</td></tr>`}).join("")||`<tr><td colspan=6 style="color:var(--dim)">no entries yet</td></tr>`;
 const wins=S.trades.filter(t=>t.pnl>0).length;$("wWin").textContent=S.trades.length?Math.round(wins/S.trades.length*100)+"%":"–";
 $("wBest").textContent=S.trades.length?sgn(Math.max(...S.trades.map(t=>t.pnl))):"–";$("wTrades").textContent=S.trades.length;
 $("entSum").textContent=`${opens.length} open · ${S.trades.length} closed`;
 let total=0;for(const b of BOTS){total+=b.cash;for(const p of Object.values(b.pos))total+=p.size*(price(p.coin)/p.entry-1)}
 const bv=$("bal");bv.textContent=usd(total);bv.className="v"+(total<80000?" neg":"");$("balsub").textContent=`${sgn(total-80000)} from $80,000 · ${S.trades.length} trades`;
 const L=S.last;if(L){const px=price(L.coin),mv=(px/L.entry-1)*100,res=L.pnl??L.size*(px/L.entry-1);$("pCoin").textContent=L.coin+(L.exit?" (closed)":"");$("pBot").textContent=L.bot;
  $("pSize").textContent=usd(L.size);$("pEntry").textContent=fmt(L.entry);$("pNow").textContent=fmt(L.exit??px)+` (${mv>=0?"+":""}${mv.toFixed(2)}%)`;
  const p=$("pPnl");p.textContent=sgn(res);p.className="big "+(res>=0?"up":"dn")}}

function drawWheel(now){const[x,W,H]=fit($("wheel"));x.clearRect(0,0,W,H);const cx=W/2,cy=H/2,R=Math.min(W,H)/2-34;
 const g=x.createRadialGradient(cx,cy,0,cx,cy,R*1.1);g.addColorStop(0,"#0d2a20");g.addColorStop(1,"transparent");x.fillStyle=g;x.fillRect(0,0,W,H);
 const t=now/1000;
 // thread ring: many thin wobbling loops
 x.lineWidth=.7;for(let k=0;k<46;k++){const ph=k*2.39,rr=R*.56+Math.sin(t*.7+ph)*R*.05;x.strokeStyle=`rgba(62,240,138,${.07+.05*Math.sin(t+ph)})`;x.beginPath();
  for(let a=0;a<=64;a++){const th=a/64*Math.PI*2,w=rr+Math.sin(th*3+ph+t*.9)*R*.035+Math.cos(th*5-ph)*R*.02;const px=cx+Math.cos(th+t*.05)*w,py=cy+Math.sin(th+t*.05)*w;a?x.lineTo(px,py):x.moveTo(px,py)}x.stroke()}
 // outer segmented ring
 x.lineWidth=4;for(let k=0;k<24;k++){const a0=k/24*Math.PI*2+t*.08;x.strokeStyle=k%3===0?"#2fd6a8":"#123a30";x.beginPath();x.arc(cx,cy,R*.86,a0,a0+.18);x.stroke()}
 // check icons on an inner ring
 const s=step,el=s?(now-s.t0)/1000:0;
 CHECKS.forEach((c,i)=>{const a=-Math.PI/2+i/CHECKS.length*Math.PI*2+Math.PI/CHECKS.length,r=R*.36,px=cx+Math.cos(a)*r,py=cy+Math.sin(a)*r;
  let col="#2a4a42",glow=0;if(s){const tt=.35+i*.28;if(el>tt+.2){col=s.res[i].ok?"#3ef08a":"#ff4d6d";glow=12}else if(el>tt){col="#ffd24d";glow=16}}
  x.shadowColor=col;x.shadowBlur=glow;x.fillStyle="#08130f";x.strokeStyle=col;x.lineWidth=2;x.beginPath();x.arc(px,py,15,0,7);x.fill();x.stroke();x.shadowBlur=0;
  x.fillStyle=col;x.font="600 9px ui-monospace,monospace";x.textAlign="center";x.textBaseline="middle";x.fillText(SHORT[i],px,py)});
 // bot nodes
 BOTS.forEach(b=>{const a=-Math.PI/2+b.i/8*Math.PI*2,px=cx+Math.cos(a)*R,py=cy+Math.sin(a)*R,on=s&&s.bot===b&&!s.done;
  if(on){const q=Math.min(1,el/.4);x.strokeStyle=b.c;x.lineWidth=1.5;x.setLineDash([4,5]);x.lineDashOffset=-t*30;x.beginPath();x.moveTo(px,py);
   x.quadraticCurveTo(cx+Math.cos(a+.5)*R*.5,cy+Math.sin(a+.5)*R*.5,px+(cx-px)*q,py+(cy-py)*q);x.stroke();x.setLineDash([]);
   for(let k=0;k<3;k++){const u=((t*.8+k/3)%1);x.fillStyle=b.c;x.beginPath();x.arc(px+(cx-px)*u,py+(cy-py)*u,2.2,0,7);x.fill()}}
  x.shadowColor=b.c;x.shadowBlur=on?26:8;x.fillStyle=b.c;x.beginPath();x.arc(px,py,on?17:13,0,7);x.fill();x.shadowBlur=0;
  x.fillStyle="#04100b";x.font="700 9px ui-monospace,monospace";x.textAlign="center";x.textBaseline="middle";x.fillText(b.n.slice(0,2),px,py);
  x.fillStyle="#cfe";x.font="600 10px ui-monospace,monospace";x.fillText(b.n,px,py+(py>cy?28:-26));
  const pn=b.cash-10000;if(pn){x.fillStyle=pn>=0?"#3ef08a":"#ff4d6d";x.font="9px ui-monospace,monospace";x.fillText(sgn(pn),px,py+(py>cy?40:-38))}});
 // core
 const pulse=1+.04*Math.sin(t*3);x.shadowColor="#3ef08a";x.shadowBlur=30;x.fillStyle="#071a12";x.strokeStyle="#3ef08a";x.lineWidth=2;
 x.beginPath();x.arc(cx,cy,R*.2*pulse,0,7);x.fill();x.stroke();x.shadowBlur=0;
 x.fillStyle="#e8fff3";x.font=`800 ${Math.round(R*.09)}px ui-monospace,monospace`;x.textAlign="center";x.textBaseline="middle";
 x.fillText(s?s.coin:"…",cx,cy-R*.03);x.fillStyle="#3ef08a";x.font="600 10px ui-monospace,monospace";
 let label="THINKING";if(s&&!s.done){const i=Math.min(CHECKS.length-1,Math.floor(Math.max(0,el-.35)/.28));label=el<.35?"READING":"CHECKING "+CHECKS[i].toUpperCase()}else if(s)label="DECIDED";
 x.fillText(label,cx,cy+R*.08)}

function drawRadar(now){const c=$("radar");if(!c.offsetParent)return;const[x,W,H]=fit(c);x.clearRect(0,0,W,H);const cx=W/2,cy=H/2,R=Math.min(W,H)/2-8;
 x.strokeStyle="#163a2e";x.lineWidth=1;for(let k=1;k<=4;k++){x.beginPath();x.arc(cx,cy,R*k/4,0,7);x.stroke()}
 x.beginPath();x.moveTo(cx-R,cy);x.lineTo(cx+R,cy);x.moveTo(cx,cy-R);x.lineTo(cx,cy+R);x.stroke();
 const sw=(now/1000*1.3)%(Math.PI*2);for(let k=0;k<30;k++){x.strokeStyle=`rgba(62,240,138,${.25*(1-k/30)})`;x.lineWidth=3;x.beginPath();x.moveTo(cx,cy);x.lineTo(cx+Math.cos(sw-k*.025)*R,cy+Math.sin(sw-k*.025)*R);x.stroke()}
 S.coins.forEach((c,i)=>{const t=S.tick[c],ch=t?t.change:0,r=R*(.25+i*.2),a=i*1.7;const px=cx+Math.cos(a)*r,py=cy+Math.sin(a)*r;
  x.fillStyle=ch>=0?"#3ef08a":"#ff4d6d";x.beginPath();x.arc(px,py,c===S.coin?5:3.5,0,7);x.fill();x.fillStyle="#cfe";x.font="600 10px ui-monospace,monospace";x.fillText(c,px+7,py-6)});
 const cut=Date.now()-9e4;S.blips=S.blips.filter(b=>b.t>cut);for(const b of S.blips){const i=S.coins.indexOf(b.coin),r=R*(.25+i*.2)+((b.t/7)%14-7),a=b.ang;
  const al=1-(Date.now()-b.t)/9e4;x.fillStyle=(b.ok?"rgba(62,240,138,":"rgba(255,77,109,")+al+")";x.beginPath();x.arc(cx+Math.cos(a)*r,cy+Math.sin(a)*r,2.2,0,7);x.fill()}
 x.fillStyle="#3ef08a";x.beginPath();x.arc(cx,cy,4,0,7);x.fill()}

function drawChart(){const cv=$("chart"),cs=series(S.coin);if(!cs)return;const[x,W,H]=fit(cv);x.clearRect(0,0,W,H);
 const n=Math.min(cs.length,Math.max(40,Math.floor((W-70)/7))),d=cs.slice(-n),pad=70,ch=H*.78,vh=H*.16;
 const cl=cs.map(r=>r[4]),e9=ema(cl,9).slice(-n),e21=ema(cl,21).slice(-n);
 let hi=Math.max(...d.map(r=>r[2])),lo=Math.min(...d.map(r=>r[3]));const m=(hi-lo)*.08||1;hi+=m;lo-=m;
 const Y=v=>8+(hi-v)/(hi-lo)*(ch-8),bw=(W-pad)/n,X=i=>i*bw+bw/2,vmax=Math.max(...d.map(r=>r[5]))||1;
 x.font="10px ui-monospace,monospace";x.textAlign="left";x.textBaseline="middle";
 for(let k=0;k<=5;k++){const v=lo+(hi-lo)*k/5,y=Y(v);x.strokeStyle="#0f2420";x.beginPath();x.moveTo(0,y);x.lineTo(W-pad,y);x.stroke();x.fillStyle="#5d7a72";x.fillText(fmt(v),W-pad+6,y)}
 d.forEach((r,i)=>{const up=r[4]>=r[1],col=up?"#3ef08a":"#ff4d6d";x.strokeStyle=col;x.fillStyle=col;x.beginPath();x.moveTo(X(i),Y(r[2]));x.lineTo(X(i),Y(r[3]));x.stroke();
  const y1=Y(Math.max(r[1],r[4])),y2=Y(Math.min(r[1],r[4]));x.fillRect(X(i)-bw*.35,y1,bw*.7,Math.max(1,y2-y1));
  x.globalAlpha=.45;const vhh=r[5]/vmax*vh;x.fillRect(X(i)-bw*.35,H-vhh-14,bw*.7,vhh);x.globalAlpha=1});
 [[e9,"#ffd24d"],[e21,"#8a7dff"]].forEach(([e,c])=>{x.strokeStyle=c;x.lineWidth=1.4;x.beginPath();e.forEach((v,i)=>i?x.lineTo(X(i),Y(v)):x.moveTo(X(i),Y(v)));x.stroke()});x.lineWidth=1;
 const t0=d[0][0]*1000,sec=d.length>1?(d[1][0]-d[0][0])*1000:3e5,idx=t=>Math.min(n-1,Math.max(0,Math.round((t-t0)/sec)));
 const tag=(i,v,txt,c,below)=>{const px=X(i),py=Y(v);x.fillStyle=c;x.beginPath();x.moveTo(px,py+(below?6:-6));x.lineTo(px-5,py+(below?14:-14));x.lineTo(px+5,py+(below?14:-14));x.fill();
  x.font="700 9px ui-monospace,monospace";const w=x.measureText(txt).width+8;x.fillRect(px-w/2,py+(below?14:-28),w,14);x.fillStyle="#04100b";x.textAlign="center";x.fillText(txt,px,py+(below?21:-21));x.textAlign="left"};
 for(const tr of S.trades.filter(t=>t.coin===S.coin)){if(tr.t>=t0)tag(idx(tr.t),tr.entry,"Buy","#3ef08a",true);if(tr.exitT>=t0)tag(idx(tr.exitT),tr.exit,sgn(tr.pnl),tr.pnl>=0?"#3ef08a":"#ff4d6d",false)}
 for(const b of BOTS){const p=b.pos[S.coin];if(!p)continue;x.setLineDash([5,5]);x.strokeStyle=b.c;x.beginPath();x.moveTo(0,Y(p.entry));x.lineTo(W-pad,Y(p.entry));x.stroke();
  x.strokeStyle="#ff4d6d88";const st=p.entry*.994;x.beginPath();x.moveTo(0,Y(st));x.lineTo(W-pad,Y(st));x.stroke();x.setLineDash([]);
  x.fillStyle=b.c;x.fillText(`${b.n} entry ${fmt(p.entry)}`,6,Y(p.entry)-8);x.fillStyle="#ff4d6d";x.fillText("stop",6,Math.min(Y(st)+8,ch-4));if(p.t>=t0)tag(idx(p.t),p.entry,"Buy","#3ef08a",true)}
 const last=d[d.length-1][4],ly=Y(last),up=last>=d[d.length-1][1];x.setLineDash([2,3]);x.strokeStyle="#ffffff44";x.beginPath();x.moveTo(0,ly);x.lineTo(W-pad,ly);x.stroke();x.setLineDash([]);
 x.fillStyle=up?"#1fbf6a":"#c43354";x.fillRect(W-pad+2,ly-9,pad-4,18);x.fillStyle="#fff";x.font="700 10px ui-monospace,monospace";x.fillText(fmt(last),W-pad+6,ly);
 x.fillStyle="#5d7a72";x.font="10px ui-monospace,monospace";x.textAlign="center";for(let i=0;i<n;i+=Math.ceil(n/6))x.fillText(hhmm(d[i][0]*1000),X(i),H-5);
 if(S.hover!=null&&S.hover<W-pad){const i=Math.max(0,Math.min(n-1,Math.floor(S.hover/bw))),r=d[i];x.strokeStyle="#ffffff33";x.beginPath();x.moveTo(X(i),0);x.lineTo(X(i),H-14);x.stroke();
  x.textAlign="left";x.fillStyle="#cfe";x.fillText(`${hhmm(r[0]*1000)}  O ${fmt(r[1])}  H ${fmt(r[2])}  L ${fmt(r[3])}  C ${fmt(r[4])}`,8,14)}
 const t=S.tick[S.coin];$("pair").textContent=S.coin+"/USD";$("cmeta").innerHTML=`${S.tf} · last <b>${fmt(last)}</b>`+(t?` · <span class="${t.change>=0?"up":"dn"}">${t.change>=0?"+":""}${t.change.toFixed(2)}%</span> 24h`:"")+` · <span style="color:#ffd24d">EMA 9</span> <span style="color:#8a7dff">EMA 21</span>`}

function spark(c,data,col){const[x,W,H]=fit(c);x.clearRect(0,0,W,H);if(!data||data.length<2)return;const hi=Math.max(...data),lo=Math.min(...data),r=hi-lo||1;
 const gr=x.createLinearGradient(0,0,0,H);gr.addColorStop(0,col+"55");gr.addColorStop(1,col+"00");x.beginPath();data.forEach((v,i)=>{const px=i/(data.length-1)*W,py=2+(hi-v)/r*(H-4);i?x.lineTo(px,py):x.moveTo(px,py)});
 x.strokeStyle=col;x.lineWidth=1.5;x.stroke();x.lineTo(W,H);x.lineTo(0,H);x.fillStyle=gr;x.fill()}
function buildCoinbar(){$("coinbar").innerHTML=S.coins.map(c=>`<div class="cc" id="cc_${c}" onclick="pick('${c}')"><div class="nm">${c} <small>${S.names[c]}</small></div><canvas id="sp_${c}"></canvas>
 <div class="px" id="px_${c}">–</div><div class="ln"><span id="ch_${c}"></span><span id="vo_${c}"></span></div><div class="rng"><i id="rg_${c}"></i></div>
 <div class="ln"><span id="lo_${c}"></span><span id="sd_${c}"></span><span id="hi_${c}"></span></div><div class="bal2"><i id="bb_${c}"></i></div><div class="ln"><span id="bl_${c}"></span><span>bids vs asks ±0.5%</span></div></div>`).join("");
 $("ctabs").innerHTML=S.coins.map(c=>`<button id="ct_${c}" onclick="pick('${c}')">${c}</button>`).join("");
 $("tfs").innerHTML=["1m","5m","15m","1h"].map(t=>`<button id="tf_${t}" onclick="pickTf('${t}')">${t}</button>`).join("")}
function drawCoinbar(){for(const c of S.coins){const t=S.tick[c];if(!t)continue;const up=t.change>=0;$("cc_"+c).className="cc"+(c===S.coin?" on":"");
 $("px_"+c).textContent="$"+fmt(t.last);$("ch_"+c).innerHTML=`<b class="${up?"up":"dn"}">${up?"+":""}${t.change.toFixed(2)}%</b> 24h`;$("vo_"+c).textContent="vol $"+big(t.volume);
 const pos=t.high>t.low?(t.last-t.low)/(t.high-t.low)*100:50;$("rg_"+c).style.left=`calc(${pos}% - 1px)`;$("lo_"+c).textContent="L "+fmt(t.low);$("hi_"+c).textContent="H "+fmt(t.high);
 $("sd_"+c).textContent=t.spread!=null?"spread "+t.spread.toFixed(3)+"%":"";const bal=t.balance??50;$("bb_"+c).style.width=bal+"%";$("bl_"+c).textContent=`bids ${bal.toFixed(0)}%`;
 spark($("sp_"+c),t.spark,up?"#3ef08a":"#ff4d6d")}
 S.coins.forEach(c=>$("ct_"+c).className=c===S.coin?"on":"");["1m","5m","15m","1h"].forEach(t=>$("tf_"+t).className=t===S.tf?"on":"")}
function pick(c){S.coin=c;drawCoinbar();loadMarket()}
function pickTf(t){S.tf=t;drawCoinbar();loadMarket()}
$("chart").addEventListener("mousemove",e=>{S.hover=e.offsetX;drawChart()});$("chart").addEventListener("mouseleave",()=>{S.hover=null;drawChart()});

function loop(now){drawWheel(now);drawRadar(now);if(step&&!step.done&&(now-step.t0)/1000>.35+CHECKS.length*.28+.4)finishScan();requestAnimationFrame(loop)}
async function boot(){buildCoinbar();try{const i=await j("/api/info");S.demo=i.demo}catch(e){}
 for(const c of S.coins)S.candles[c+"|1h"]=S.candles[c+"|1h"]||demoCandles(c,"1h");
 await Promise.all([loadMarket(),loadTickers()]);renderSide();requestAnimationFrame(loop);startScan();
 setInterval(()=>{if(!step||step.done)startScan()},3200);setInterval(loadMarket,15000);setInterval(loadTickers,10000);
 setInterval(()=>{if(!S.live.mkt&&!S.live.tick){wiggle();drawChart();drawCoinbar()}renderSide()},2000);setInterval(()=>$("clock").textContent=new Date().toLocaleString(),1000)}
window.addEventListener("resize",drawChart);boot();
</script></body></html>
"""

if __name__ == "__main__":
    main()
