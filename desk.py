"""desk.py - the Trading Desk: a modern, view-only screen for the Memecoin Desk (Grok's LEAD and its 8 bots).

    python desk.py            # opens http://localhost:8810: the normal view ("Waiting for Memecoin Desk data")
    python desk.py --demo     # DEMO view: made-up memecoins and a made-up run of the desk's workflow, no internet
    python desk.py --no-open  # don't open the browser

What it shows: a wheel with LEAD in the middle and the 8 Memecoin Desk bots around it (HOUND, VAULT, FLASH,
CASHOUT, ALARM, SHADOW, ECHO, CHIEF), the desk's workflow steps, a memecoin candle chart with the paper entry,
take-profit tiers and trailing exit, a desk log, paper entries, and a strip of tracked tokens (each with its
Solana token address, so tickers can't collide). Market Mode at the top is BTC and SOL from Coinbase's public prices.

View only, on purpose:
- The Memecoin Desk shares no data with this page yet. Until it does, the normal view shows "Waiting for Memecoin
  Desk data" and simulates nothing. Wiring in the desk's real data needs Grok and Parker's approval.
- The DEMO view's tokens, addresses, prices, decisions and paper trades are all made up and labelled DEMO.
- It reads only Coinbase's public BTC/SOL prices (no keys, no account), writes no files, never touches data/, the
  paper accounts or any bot, listens on this PC only (127.0.0.1) and answers GET requests only.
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
        wanted = [c for c in query.get("coins", ",".join(coins.ORDER)).split(",") if c in coins.COINS]
        if not wanted:
            return 400, dict(ok=False, error="unknown coins")
        out, errors = {}, 0
        for c in wanted:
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
<title>Trading Desk · Memecoin Desk</title>
<style>
:root{--bg:#0D1117;--panel:#151B23;--line:#293341;--txt:#E6EDF3;--dim:#8B98A9;--mute:#5C6878;--up:#3DDC97;--dn:#FF6B6B;--amb:#F2B84B;
--sans:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--mono:ui-monospace,"SF Mono","Cascadia Mono",Consolas,monospace}
[hidden]{display:none!important}
*{box-sizing:border-box}html,body{overflow-x:hidden;margin:0;background:var(--bg);color:var(--txt);font:13px/1.4 var(--sans)}
.num,.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.up{color:var(--up)}.dn{color:var(--dn)}.amb{color:var(--amb)}.dim{color:var(--dim)}.mute{color:var(--mute)}
.wrap{max-width:1600px;margin:0 auto;padding:0 14px 64px}
header{display:flex;align-items:center;gap:14px;height:52px;border-bottom:1px solid var(--line);margin:0 -14px 12px;padding:0 14px}
.brand{white-space:nowrap;display:flex;align-items:center;gap:8px;font-weight:650;font-size:15px;letter-spacing:-.2px}.brand small{font-weight:400;color:var(--dim);font-size:12px}
.status{display:flex;align-items:center;gap:6px;color:var(--dim);font-size:12px;white-space:nowrap;min-width:0;overflow:hidden}
.sdot{width:7px;height:7px;border-radius:50%;background:var(--up);flex:none}.sdot.amb{background:var(--amb)}.sdot.off{background:var(--mute)}
.demo{display:inline-block;font:600 10px var(--sans);letter-spacing:.6px;color:var(--amb);border:1px solid #5a4a22;border-radius:4px;padding:0 5px;line-height:16px;vertical-align:1px}
.bal{margin-left:auto;text-align:right;line-height:1.15;white-space:nowrap}.bal .k{font-size:11px;color:var(--dim)}.bal .v{font:600 18px var(--mono);font-variant-numeric:tabular-nums}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px;min-width:0}
.ph{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600;color:var(--dim);margin-bottom:8px}.ph .r{margin-left:auto;font-weight:400}
.main{display:grid;grid-template-columns:minmax(0,1fr) 340px;grid-template-areas:"chart sig" "sub sig";align-items:start;gap:12px}
.chartP{grid-area:chart}.sig{grid-area:sig}.sub2{grid-area:sub}
.chartHead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.chartHead .pair{font-weight:650;font-size:16px}.chartHead .mint{font:11px var(--mono);color:var(--dim)}.chartHead .px{font:600 22px var(--mono);font-variant-numeric:tabular-nums}
.tabs{display:flex;gap:4px;flex-wrap:wrap}.tabs.r{margin-left:auto}
.tabs button{background:transparent;color:var(--dim);border:1px solid var(--line);border-radius:6px;font:500 12px var(--sans);padding:3px 9px;cursor:pointer}
.tabs button.on{background:#1F2833;color:var(--txt);border-color:#3A4656}
.cwrap{position:relative;height:400px;margin-top:8px}   /* plot incl. volume: 400 px on desktop (ChatGPT #269) */
#chart{position:absolute;inset:0;width:100%;height:100%;display:block;cursor:crosshair;touch-action:pan-y}
.wait{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:6px;text-align:center;color:var(--dim);border:1px dashed var(--line);border-radius:8px}
.wait b{color:var(--txt);font-size:15px;font-weight:600}
#marks{position:absolute;inset:0;pointer-events:none}
.mk{position:absolute;left:6px;height:18px;pointer-events:auto;background:#0D1117;border:1px solid #8B98A9;border-radius:4px;color:#E6EDF3;font:600 11px var(--sans);padding:0 6px;cursor:pointer;line-height:16px}
.mk:focus-visible{outline:2px solid #E6EDF3;outline-offset:2px}
#tip{position:absolute;display:none;background:#0D1117;border:1px solid #3A4656;border-radius:6px;padding:6px 8px;font:12px var(--mono);pointer-events:none;z-index:3;white-space:nowrap}
.legend{font-size:11px;color:var(--dim);margin-top:4px}.legend i{display:inline-block;width:10px;height:0;vertical-align:3px;margin:0 4px 0 10px;border-top:2px solid}
.sig{display:flex;flex-direction:column;gap:10px}
#wheel{width:100%;height:230px;display:block}
.verdict{display:flex;align-items:center;gap:10px}
.vtag{font:700 15px var(--mono);padding:4px 12px;border-radius:6px;border:1px solid var(--line);color:var(--dim);min-width:92px;text-align:center}
.vtag.ADMIT,.vtag.ENTER{color:var(--up);border-color:#2a6a52;background:#12261f}.vtag.REJECT,.vtag.EXIT{color:var(--dn);border-color:#6a2f35;background:#2a1719}
.vtag.CHECKING{color:var(--amb);border-color:#5a4a22}.vtag.WAITING{color:var(--mute)}
.why{font-size:12px;color:var(--dim);margin-top:4px}
.kv{display:flex;justify-content:space-between;gap:8px;font-size:12px;margin:3px 0;color:var(--dim)}.kv b{color:var(--txt);font:500 12px var(--mono);font-variant-numeric:tabular-nums;text-align:right}
.steps .row{display:grid;grid-template-columns:16px 1fr auto;align-items:center;gap:8px;font-size:12px;margin:4px 0}
.steps .d{width:8px;height:8px;border-radius:50%;background:#3A4656;justify-self:center}
.steps .row.on .d{background:var(--amb)}.steps .row.ok .d{background:var(--up)}.steps .row.no .d{background:var(--dn)}
.steps .row.plan{color:var(--mute)}.steps .row.on span:nth-child(2){color:var(--amb)}
.steps .t{font-size:10px;color:var(--mute)}
.sub2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.log{max-height:280px;overflow:auto}
.log .e{display:grid;grid-template-columns:42px 62px 58px 1fr auto;gap:8px;padding:5px 0;border-bottom:1px solid #1F2833;font-size:12px}
.log .e .t{color:var(--mute)}.tag{font:600 11px var(--mono)}.tag.ADMIT,.tag.ENTER,.tag.TP{color:var(--up)}.tag.REJECT,.tag.EXIT{color:var(--dn)}.tag.FOUND,.tag.WATCH{color:var(--dim)}
table{width:100%;border-collapse:collapse;font-size:12px}th{font-weight:500;color:var(--dim);text-align:left;padding:4px;border-bottom:1px solid var(--line)}
td{padding:5px 4px;border-bottom:1px solid #1F2833}td.n,th.n{text-align:right}
.empty{color:var(--mute);font-size:12px;padding:8px 0}
details.logbox summary{list-style:none;cursor:pointer}details.logbox summary::-webkit-details-marker{display:none}
@media (min-width:901px){details.logbox>summary{pointer-events:none}}
.strip{position:fixed;left:0;right:0;bottom:0;background:#0D1117f2;border-top:1px solid var(--line);z-index:5}
.strip .in{max-width:1600px;margin:0 auto;display:flex;overflow-x:auto;scrollbar-width:none}
.strip .none{padding:12px 14px;color:var(--mute);font-size:12px}
.cc{flex:1 0 0;min-width:240px;display:grid;grid-template-columns:minmax(0,1fr) auto 60px;grid-template-rows:auto auto;column-gap:8px;padding:6px 14px;border-right:1px solid var(--line);cursor:pointer}
.cc:last-child{border-right:0}.cc.on{background:#151B23;box-shadow:inset 0 2px 0 var(--txt)}
.cc .sym{font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.cc .sym small{font:400 10px var(--mono);color:var(--mute);margin-left:4px}
.cc .c{font:500 12px var(--mono);text-align:right;font-variant-numeric:tabular-nums}
.cc .spk{grid-column:3;grid-row:1/3;width:60px;height:26px;align-self:center}
.cc .m{grid-column:1/3;display:flex;gap:10px;font:11px var(--mono);color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden}
.note{font-size:11px;color:var(--mute);margin-top:10px}
@media (max-width:900px){.wrap{padding:0 10px 70px}header{margin:0 -10px 10px;padding:0 10px;gap:8px}
 .main,.sub2{grid-template-columns:1fr}.main{grid-template-areas:"chart" "sig" "sub"}.cwrap{height:300px}.chartHead .px{font-size:20px}.tabs.r{margin-left:0}
 .bal .v{font-size:15px}.status .src{display:none}.brand small{display:none}#wheel{height:170px}.cc{flex:0 0 78%;scroll-snap-align:start}.strip .in{scroll-snap-type:x mandatory}.log{max-height:none}}
</style></head><body><div class="wrap">
<header>
 <div class="brand"><svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true"><line x1="7" y1="2" x2="7" y2="20" stroke="#3DDC97" stroke-width="1.5"/><rect x="4" y="6" width="6" height="9" rx="1" fill="#3DDC97"/><line x1="15" y1="4" x2="15" y2="19" stroke="#FF6B6B" stroke-width="1.5"/><rect x="12" y="8" width="6" height="7" rx="1" fill="#FF6B6B"/></svg>Trading Desk <small>Memecoin Desk</small></div>
 <div class="status" title="Market Mode is a BTC/SOL regime reading, not an agent"><span class="sdot off" id="sdot"></span><span id="srcTxt">Market Mode: connecting…</span></div>
 <div class="bal"><div class="k" id="balK">Paper P&amp;L</div><div class="v" id="bal">–</div></div>
</header>

<div class="main">
 <div class="panel chartP">
  <div class="chartHead"><span class="pair" id="pair">No token</span><span class="mint" id="mint"></span><span class="px" id="cpx"></span><span class="num" id="cchg"></span><span class="srcl dim" id="csrc"></span>
   <div class="tabs" id="ttabs"></div><div class="tabs r" id="tfs"></div></div>
  <div class="cwrap"><canvas id="chart"></canvas><div id="marks"></div><div id="tip" role="tooltip"></div>
   <div class="wait" id="wait"><b>Waiting for Memecoin Desk data</b><span>Charts appear when Grok's Memecoin Desk shares the tokens it tracks.</span><span class="mute">Nothing is simulated in this view. Open the <a href="?demo=1" style="color:var(--dim)">DEMO view</a> to preview with made-up tokens.</span></div></div>
  <div class="legend" id="legend"><i style="border-color:#F2B84B"></i>EMA 9<i style="border-color:#8FA3FF"></i>EMA 21<i style="border-color:#E6EDF3;border-top-style:dashed"></i>paper entry<i style="border-color:#3DDC97;border-top-style:dotted"></i>take-profit tiers<i style="border-color:#F2B84B;border-top-style:dashed"></i>trailing exit</div>
 </div>
 <div class="panel sig">
  <div class="ph">Memecoin Desk <span class="demo" id="sigDemo" hidden>DEMO</span><span class="r" id="vCoin"></span></div>
  <canvas id="wheel" aria-label="LEAD in the middle with the 8 Memecoin Desk bots around it"></canvas>
  <div><div class="verdict"><span class="vtag WAITING" id="verdict">WAITING</span><span class="dim" id="vWho"></span></div><div class="why" id="vWhy">No Memecoin Desk activity yet.</div></div>
  <div class="steps" id="steps"></div>
  <div class="kv" style="margin-top:4px">Open paper trades<b id="sOpen">–</b></div><div class="kv">Admitted / rejected<b id="sAR">–</b></div>
 </div>
 <div class="sub2">
  <div class="panel"><details class="logbox" id="logbox" open><summary class="ph">Desk log <span class="demo" id="logDemo" hidden>DEMO</span><span class="r" id="logSum">newest first</span></summary><div class="log" id="log"></div></details></div>
  <div class="panel"><div class="ph">Paper entries <span class="demo" id="entDemo" hidden>DEMO</span><span class="r" id="entSum"></span></div>
   <table><thead><tr><th>Time</th><th>Token</th><th class="n">Entry</th><th class="n">Move</th><th>Exit plan</th><th class="n">Result</th></tr></thead><tbody id="ent"></tbody></table></div>
 </div>
</div>
<div class="note" id="note">View only. The Memecoin Desk (Grok's LEAD and its 8 bots) has not shared data with this page yet, so nothing below is simulated. Market Mode at the top is BTC and SOL from Coinbase's public prices.</div>
</div>
<div class="strip"><div class="in" id="strip"></div></div>
<script>
const $=id=>document.getElementById(id);
const P=new URLSearchParams(location.search);
const CALM=matchMedia("(prefers-reduced-motion: reduce)").matches;
// The Memecoin Desk roster (vault, Dec 2026): LEAD assigns work and approves nothing; 8 bots around it.
const LEAD={n:"LEAD",role:"memcoin trader · assigns work, approves nothing"};
const BOTS=[["HOUND","#6EA8FE","discovery: new pools, volume spikes, LP adds","built"],["VAULT","#3DDC97","safety: token identity, authorities, Token-2022, holders","built"],
 ["FLASH","#F2B84B","the only writer of the simulated ledger","built"],["CASHOUT","#5CC8D7","take-profit +25/+60/+120% and trailing exits","built"],
 ["ALARM","#FF6B6B","risk, HALT latch and kill switch","design only"],["SHADOW","#B392F0","smart wallets","deferred"],
 ["ECHO","#E38FD1","hype score, max +15%, never a trigger","deferred"],["CHIEF","#F0883E","Telegram alerts and run reports","design only"]]
 .map(([n,c,role,state],i)=>({n,c,role,state,i}));
const BOT=Object.fromEntries(BOTS.map(b=>[b.n,b]));
// The desk's workflow; the current build (v16) runs steps 1, 4 and 8 only. Exits are CASHOUT's.
const STEPS=[{n:"Discover",a:"HOUND",built:1},{n:"AI-name block",a:"LEAD"},{n:"$20K cap floor",a:"LEAD"},{n:"Safety check",a:"VAULT",built:1},
 {n:"Social check (> $1.5M)",a:"ECHO"},{n:"$20K–$100K band",a:"LEAD"},{n:"Watch, then confirm",a:"LEAD"},{n:"Paper entry 0.1 SOL",a:"FLASH",built:1}];
const TIERS=[25,60,120],TRAIL_ARM=25,TRAIL=20,SIZE=0.1,MAX_OPEN=3;
const S={demo:false,tokens:[],sel:null,tf:"1m",candles:{},mm:{},mmSrc:{},log:[],open:[],closed:[],admit:0,reject:0,markers:[],hover:null};
const fmt=(v,d)=>{if(v==null||isNaN(v))return"–";return v.toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d})};
const fp=v=>{if(v==null||isNaN(v))return"–";if(v>=1)return fmt(v,2);const z=Math.max(0,-Math.floor(Math.log10(v))-1);return v.toFixed(Math.min(z+4,12))};   // tiny memecoin prices
const usdK=v=>v>=1e6?"$"+(v/1e6).toFixed(2)+"M":v>=1e3?"$"+(v/1e3).toFixed(1)+"K":"$"+fmt(v,0);
const sol=v=>(v>=0?"+":"−")+Math.abs(v).toFixed(4)+" SOL";const pct=v=>(v>=0?"+":"−")+Math.abs(v).toFixed(1)+"%";
const hhmm=t=>new Date(t).toTimeString().slice(0,5),hms=t=>new Date(t).toTimeString().slice(0,8);
const shortMint=m=>m.slice(0,4)+"…"+m.slice(-4);
function fit(c){const r=c.getBoundingClientRect(),d=window.devicePixelRatio||1;if(c.width!==Math.round(r.width*d)||c.height!==Math.round(r.height*d)){c.width=Math.round(r.width*d);c.height=Math.round(r.height*d)}const x=c.getContext("2d");x.setTransform(d,0,0,d,0,0);return[x,r.width,r.height]}
async function j(u){const r=await fetch(u,{cache:"no-store"});return r.json()}

// ---------- Market Mode (BTC/SOL regime reading from Coinbase's public prices; a flag, not an agent)
const STALE_MS=60000;
async function loadMode(){let got={};try{const d=await j("/api/tickers?coins=BTC,SOL");if(d.ok)got=d.tickers||{}}catch(e){}
 for(const c of ["BTC","SOL"])if(got[c]){S.mm[c]=got[c];S.mmSrc[c]=Date.now()}drawMode()}
function modeOffline(){$("sdot").className="sdot off";$("srcTxt").innerHTML='<span class="src">Market Mode: </span><span class="mute">offline in DEMO</span>'}
function drawMode(){const parts=["BTC","SOL"].map(c=>{const t=S.mm[c];if(!t)return null;const st=Date.now()-S.mmSrc[c]>STALE_MS;
  return`${c} <span class="${t.change>=0?"up":"dn"} num">${pct(t.change)}</span>${st?' <span class="amb">stale</span>':""}`}).filter(Boolean);
 const fresh=["BTC","SOL"].every(c=>S.mm[c]&&Date.now()-S.mmSrc[c]<=STALE_MS);
 $("sdot").className="sdot"+(fresh?"":parts.length?" amb":" off");
 $("srcTxt").innerHTML=`<span class="src">Market Mode: </span>`+(parts.length?parts.join(" · ")+` <span class="mute">Coinbase ${hms(Math.max(...["BTC","SOL"].map(c=>S.mmSrc[c]||0)))}</span>`:'<span class="mute">no market data</span>')}

// ---------- DEMO fixtures: made-up memecoins with made-up Solana-style mints, clearly labelled
function rng(seed){return()=>{seed=(seed*16807)%2147483647;return seed/2147483647}}
const FIX=[["DEMOPUP","Demo Pup"],["DEMOFROG","Demo Frog"],["DEMOCAT","Demo Cat"],["DEMOBONK","Demo Bonk"],["DEMOMOON","Demo Moon"]];
function demoMint(i){const A="123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz",r=rng(97+i*7919);let m="DEMo";while(m.length<44)m+=A[Math.floor(r()*A.length)];return m}
function demoTokens(){return FIX.map(([sym,name],i)=>{const r=rng(31+i*101);return{sym,name,mint:demoMint(i),mcap:[18e3,46e3,72e3,140e3,2.1e6][i],liq:[12,41,55,88,240][i],
 holders:[90,410,620,1100,5200][i],auth:true,unknown:i===3,price:[0.0000081,0.0000462,0.000071,0.00014,0.0021][i]}})}
function demoCandles(t,tf){const sec={"1m":60,"5m":300}[tf],r=rng(t.sym.length*977+sec);const now=Math.floor(Date.now()/1000/sec)*sec;let p=1,out=[];
 for(let i=179;i>=0;i--){const o=p,c=o*(1+(r()-.47)*.06);out.push([now-i*sec,o,Math.max(o,c)*(1+r()*.03),Math.min(o,c)*(1-r()*.03),c,r()*40+5]);p=c}
 const k=t.price/p;return out.map(x=>[x[0],x[1]*k,x[2]*k,x[3]*k,x[4]*k,x[5]])}
function demoWiggle(){for(const t of S.tokens){const f=1+(Math.random()-.47)*.04;t.price*=f;t.mcap*=f;
 for(const tf of ["1m","5m"]){const cs=S.candles[t.mint+"|"+tf];if(!cs)continue;const b=cs[cs.length-1];b[4]=t.price;b[2]=Math.max(b[2],t.price);b[3]=Math.min(b[3],t.price)}}}

// ---------- DEMO workflow animation (made-up; the real desk's decisions are not wired in)
let run=null;const STEP_S=.45;
function startRun(){if(!S.demo||!S.tokens.length)return;const t=S.tokens[Math.floor(Math.random()*S.tokens.length)];
 const vault=t.unknown?{ok:false,why:"UNKNOWN never passes"}:t.liq<30?{ok:false,why:`liquidity ${t.liq} SOL < 30 SOL floor`}:!t.auth?{ok:false,why:"mint/freeze authority not revoked"}:t.holders<150?{ok:false,why:`only ${t.holders} holders`}:{ok:true,why:`liquidity ${t.liq} SOL · authorities revoked · ${t.holders} holders`};
 run={t,vault,t0:performance.now(),done:false};$("vCoin").textContent=`HOUND → ${t.sym}`;setVerdict("CHECKING","",`HOUND found ${t.sym} (${shortMint(t.mint)})`)}
function setVerdict(tag,who,why){const v=$("verdict");v.className="vtag "+tag;v.textContent=tag;$("vWho").textContent=who;$("vWhy").textContent=why}
function stepIndex(){return run?Math.floor((performance.now()-run.t0)/1000/STEP_S):-1}
function finishRun(){const{t,vault}=run;run.done=true;const now=Date.now();
 addLog("HOUND","FOUND",t,`new pool · mcap ${usdK(t.mcap)}`);
 if(!vault.ok){S.reject++;addLog("VAULT","REJECT",t,vault.why);setVerdict("REJECT","VAULT · "+t.sym,vault.why)}
 else{S.admit++;addLog("VAULT","ADMIT",t,vault.why);
  const has=S.open.find(o=>o.mint===t.mint);
  if(has){addLog("FLASH","WATCH",t,"already holding");setVerdict("ADMIT","VAULT · "+t.sym,"already holding, no new entry")}
  else if(S.open.length>=MAX_OPEN){addLog("FLASH","WATCH",t,`max ${MAX_OPEN} open`);setVerdict("ADMIT","VAULT · "+t.sym,`no entry: max ${MAX_OPEN} open`)}
  else{const o={mint:t.mint,sym:t.sym,entry:t.price,t:now,size:SIZE,tier:0,peak:t.price,armed:false,taken:0};S.open.push(o);addLog("FLASH","ENTER",t,`paper entry ${SIZE} SOL @ ${fp(t.price)}`);setVerdict("ENTER","FLASH · "+t.sym,`paper entry ${SIZE} SOL @ ${fp(t.price)}`)}}
 render()}
function manageExits(){for(const o of [...S.open]){const t=S.tokens.find(x=>x.mint===o.mint);if(!t)continue;const mv=(t.price/o.entry-1)*100;o.peak=Math.max(o.peak,t.price);
 while(o.tier<TIERS.length&&mv>=TIERS[o.tier]){addLog("CASHOUT","TP",t,`take-profit tier +${TIERS[o.tier]}% hit`);o.tier++}
 if(mv>=TRAIL_ARM)o.armed=true;
 if(o.armed&&t.price<=o.peak*(1-TRAIL/100)){close(o,t,"trailing exit (20% below peak)")}}}
function close(o,t,why){const pnl=o.size*(t.price/o.entry-1);Object.assign(o,{exit:t.price,exitT:Date.now(),pnl,why});S.open=S.open.filter(x=>x!==o);S.closed.unshift(o);addLog("CASHOUT","EXIT",t,why,pnl)}
function addLog(agent,act,t,why,pnl){S.log.unshift({t:Date.now(),agent,act,sym:t.sym,mint:t.mint,why,pnl});S.log.length=Math.min(S.log.length,60)}

// ---------- render
function render(){const demo=S.demo;["sigDemo","logDemo","entDemo"].forEach(i=>$(i).hidden=!demo);
 $("note").textContent=demo?"DEMO view: every token, mint address, price, decision and paper trade here is made up to preview the layout. It is not the Memecoin Desk's real activity. Market Mode at the top is BTC and SOL from Coinbase's public prices.":
  "View only. The Memecoin Desk (Grok's LEAD and its 8 bots) has not shared data with this page yet, so nothing below is simulated. Market Mode at the top is BTC and SOL from Coinbase's public prices.";
 const idx=stepIndex();
 $("steps").innerHTML=STEPS.map((s,i)=>{let cls=s.built?"":"plan";if(run&&s.built){if(run.done||idx>i)cls=(i===3&&!run.vault.ok)?"no":(i===7&&!run.vault.ok)?"":"ok";else if(idx===i)cls="on"}
  if(run&&!s.built&&idx===i&&!run.done)cls="plan on";
  return`<div class="row ${cls}"><span class="d"></span><span>${i+1}. ${s.n}</span><span class="t">${s.built?s.a:"planned"}</span></div>`}).join("");
 if(!demo){$("sOpen").textContent="–";$("sAR").textContent="–";$("bal").textContent="–";$("balK").textContent="Paper P&L";$("bal").title="No Memecoin Desk data yet";
  $("log").innerHTML='<div class="empty">No Memecoin Desk activity yet.</div>';$("ent").innerHTML='<tr><td colspan=6 class="empty">No paper entries yet.</td></tr>';$("entSum").textContent="";$("logSum").textContent="";return}
 $("sOpen").textContent=`${S.open.length} / ${MAX_OPEN}`;$("sAR").textContent=`${S.admit} / ${S.reject}`;
 const real=S.closed.reduce((a,o)=>a+o.pnl,0),unreal=S.open.reduce((a,o)=>{const t=S.tokens.find(x=>x.mint===o.mint);return a+o.size*(t.price/o.entry-1)},0),tot=real+unreal;
 $("balK").innerHTML='Paper P&amp;L <span class="demo">DEMO</span>';const bv=$("bal");bv.textContent=sol(tot);bv.className="v "+(tot>=0?"up":"dn");
 $("log").innerHTML=S.log.map(e=>`<div class="e"><span class="t num">${hhmm(e.t)}</span><span style="color:${(BOT[e.agent]||{}).c||"#E6EDF3"}">${e.agent}</span><span class="tag ${e.act}">${e.act}</span><span class="dim"><b class="mono" style="color:var(--txt)">${e.sym}</b> · ${e.why}</span><span class="num ${e.pnl==null?"":e.pnl>=0?"up":"dn"}">${e.pnl==null?"":sol(e.pnl)}</span></div>`).join("")||'<div class="empty">Starting…</div>';
 $("logSum").textContent=S.log.length?`${S.log[0].agent} ${S.log[0].act} ${S.log[0].sym}`:"";
 const rows=[...S.open,...S.closed].slice(0,8);
 $("ent").innerHTML=rows.map(o=>{const t=S.tokens.find(x=>x.mint===o.mint),px=o.exit??t.price,mv=(px/o.entry-1)*100,res=o.pnl??o.size*(px/o.entry-1);
  const plan=o.exit?o.why:o.armed?`trail armed · tier ${o.tier}/3`:`next TP +${TIERS[o.tier]??"–"}%`;
  return`<tr><td class="num">${hhmm(o.t)}</td><td><b>${o.sym}</b> <span class="mute mono" style="font-size:10px">${shortMint(o.mint)}</span></td><td class="n num">${fp(o.entry)}</td><td class="n num ${mv>=0?"up":"dn"}">${pct(mv)}</td><td class="dim">${plan}</td><td class="n num ${res>=0?"up":"dn"}">${o.exit?"":"open "}${sol(res)}</td></tr>`}).join("")||'<tr><td colspan=6 class="empty">No paper entries yet.</td></tr>';
 $("entSum").textContent=`${S.open.length} open · ${S.closed.length} closed · ${SIZE} SOL each`}

function drawWheel(now){const[x,W,H]=fit($("wheel"));x.clearRect(0,0,W,H);const cx=W/2,cy=H/2,R=Math.min(W,H)/2-26;
 x.strokeStyle="#293341";x.lineWidth=1;x.beginPath();x.arc(cx,cy,R,0,7);x.stroke();
 const idx=stepIndex(),cur=run&&!run.done&&idx>=0&&idx<STEPS.length?STEPS[idx]:null,actv=cur?cur.a:null;
 BOTS.forEach(b=>{const a=-Math.PI/2+b.i/8*Math.PI*2,px=cx+Math.cos(a)*R,py=cy+Math.sin(a)*R,on=actv===b.n,off=b.state!=="built";
  if(on){x.strokeStyle=b.c;x.globalAlpha=.7;x.beginPath();x.moveTo(px,py);x.lineTo(cx,cy);x.stroke();x.globalAlpha=1}
  x.globalAlpha=off?.45:1;x.fillStyle=on?b.c:"#151B23";x.strokeStyle=b.c;x.lineWidth=1.5;if(off)x.setLineDash([2,2]);x.beginPath();x.arc(px,py,on?8:6,0,7);x.fill();x.stroke();x.setLineDash([]);
  x.fillStyle=on?"#E6EDF3":"#8B98A9";x.font=`${on?600:400} 10px system-ui,sans-serif`;const side=px<cx-4?-1:px>cx+4?1:0;x.textAlign=side<0?"right":side>0?"left":"center";x.textBaseline="middle";
  x.fillText(b.n,px+side*12,py+(side?0:(py<cy?-14:14)));x.globalAlpha=1});
 const leadOn=actv==="LEAD";x.fillStyle=leadOn?"#1F2833":"#0D1117";x.strokeStyle=leadOn?"#F2B84B":"#3A4656";x.lineWidth=1.5;x.beginPath();x.arc(cx,cy,R*.36,0,7);x.fill();x.stroke();
 x.fillStyle="#E6EDF3";x.font="600 12px system-ui,sans-serif";x.textAlign="center";x.textBaseline="middle";x.fillText("LEAD",cx,cy-8);
 x.font="10px system-ui,sans-serif";
 if(!S.demo){x.fillStyle="#5C6878";x.fillText("waiting for data",cx,cy+8);return}
 const lab=!run?"":run.done?$("verdict").textContent:cur?(cur.built?cur.n.toLowerCase():"planned step"):"";
 const tag=$("verdict").textContent;x.fillStyle=!run||!run.done?"#F2B84B":tag==="ENTER"||tag==="ADMIT"?"#3DDC97":tag==="REJECT"?"#FF6B6B":"#8B98A9";x.fillText(run?`${run.t.sym}`:"",cx,cy+6);x.fillText(lab,cx,cy+19)}

// ---------- chart
function ema(a,n){const k=2/(n+1);let e=a[0];return a.map(v=>e=v*k+e*(1-k))}
function drawChart(){const cv=$("chart"),t=S.tokens.find(x=>x.mint===S.sel),cs=t&&S.candles[t.mint+"|"+S.tf];$("wait").hidden=!!cs;$("legend").hidden=!cs;
 const[x,W,H]=fit(cv);x.clearRect(0,0,W,H);if(!cs){placeMarks([]);$("pair").textContent="No token";$("mint").textContent="";$("cpx").textContent="";$("cchg").textContent="";$("csrc").textContent="";return}
 x.font="11px ui-monospace,monospace";const pw=Math.max(...cs.flatMap(r=>[x.measureText(fp(r[2])).width,x.measureText(fp(r[3])).width]));
 const pad=Math.ceil(pw)+14,n=Math.min(cs.length,Math.max(40,Math.floor((W-pad)/(W<500?5:7)))),d=cs.slice(-n),ch=H*.8,vh=H*.13;
 const cl=cs.map(r=>r[4]),e9=ema(cl,9).slice(-n),e21=ema(cl,21).slice(-n),o=S.open.find(p=>p.mint===t.mint);
 const lv=o?[o.entry,...TIERS.slice(o.tier).map(p=>o.entry*(1+p/100)).slice(0,1),...(o.armed?[o.peak*(1-TRAIL/100)]:[])]:[];
 let hi=Math.max(...d.map(r=>r[2]),...lv),lo=Math.min(...d.map(r=>r[3]),...lv);const m=(hi-lo)*.06||hi*.01;hi+=m;lo-=m;
 const Y=v=>6+(hi-v)/(hi-lo)*(ch-6),bw=(W-pad)/n,X=i=>i*bw+bw/2,vmax=Math.max(...d.map(r=>r[5]))||1;
 x.textBaseline="middle";x.textAlign="left";
 for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4,y=Y(v);x.strokeStyle="#1F2833";x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(W-pad,y);x.stroke();x.fillStyle="#5C6878";x.fillText(fp(v),W-pad+6,y)}
 d.forEach((r,i)=>{const col=r[4]>=r[1]?"#3DDC97":"#FF6B6B";x.strokeStyle=col;x.fillStyle=col;x.beginPath();x.moveTo(X(i),Y(r[2]));x.lineTo(X(i),Y(r[3]));x.stroke();
  const y1=Y(Math.max(r[1],r[4])),y2=Y(Math.min(r[1],r[4]));x.fillRect(X(i)-bw*.33,y1,Math.max(1,bw*.66),Math.max(1,y2-y1));
  x.globalAlpha=.35;const h=r[5]/vmax*vh;x.fillRect(X(i)-bw*.33,H-h-16,Math.max(1,bw*.66),h);x.globalAlpha=1});
 [[e9,"#F2B84B"],[e21,"#8FA3FF"]].forEach(([e,c])=>{x.strokeStyle=c;x.lineWidth=1.2;x.beginPath();e.forEach((v,i)=>i?x.lineTo(X(i),Y(v)):x.moveTo(X(i),Y(v)));x.stroke()});x.lineWidth=1;
 const lines=[];if(o){lines.push({y:Y(o.entry),price:o.entry,kind:"paper entry",who:"FLASH",c:"#E6EDF3",dash:[4,4]});
  TIERS.forEach((p,i)=>{if(i>=o.tier){const v=o.entry*(1+p/100);if(v<=hi&&v>=lo)lines.push({y:Y(v),price:v,kind:`take-profit +${p}%`,who:"CASHOUT",c:"#3DDC97",dash:[1,3]})}});
  if(o.armed){const v=o.peak*(1-TRAIL/100);lines.push({y:Y(v),price:v,kind:"trailing exit",who:"CASHOUT",c:"#F2B84B",dash:[4,4]})}}
 for(const l of lines){x.setLineDash(l.dash);x.strokeStyle=l.c;x.beginPath();x.moveTo(0,l.y);x.lineTo(W-pad,l.y);x.stroke()}x.setLineDash([]);
 lines.sort((a,b)=>a.y-b.y);const groups=[];for(const l of lines){const g=groups[groups.length-1];if(g&&l.y-g[g.length-1].y<16)g.push(l);else groups.push([l])}
 placeMarks(groups.map(g=>({y:g.reduce((a,l)=>a+l.y,0)/g.length,items:g})));
 const t0=d[0][0]*1000,sec=d.length>1?(d[1][0]-d[0][0])*1000:6e4,idx=tt=>Math.min(n-1,Math.max(0,Math.round((tt-t0)/sec)));
 const tri=(i,v,c,below)=>{const px=X(i),py=Y(v)+(below?7:-7);x.fillStyle=c;x.beginPath();x.moveTo(px,py);x.lineTo(px-4,py+(below?7:-7));x.lineTo(px+4,py+(below?7:-7));x.fill()};
 for(const p of [...S.open,...S.closed].filter(p=>p.mint===t.mint)){if(p.t>=t0)tri(idx(p.t),p.entry,"#3DDC97",true);if(p.exitT>=t0)tri(idx(p.exitT),p.exit,"#FF6B6B",false)}
 const last=d[d.length-1][4],ly=Y(last),up=last>=d[d.length-1][1];x.fillStyle=up?"#3DDC97":"#FF6B6B";x.fillRect(W-pad+1,ly-9,pad-2,18);
 x.fillStyle="#0D1117";x.font="600 11px ui-monospace,monospace";x.textAlign="left";x.fillText(fp(last),W-pad+5,ly+.5);
 x.fillStyle="#5C6878";x.font="11px ui-monospace,monospace";x.textAlign="center";const every=Math.ceil(n/(W<500?4:7));for(let i=every;i<n;i+=every)x.fillText(hhmm(d[i][0]*1000),X(i),H-6);
 if(S.hover&&S.hover.x<W-pad){const i=Math.max(0,Math.min(n-1,Math.floor(S.hover.x/bw))),r=d[i];x.strokeStyle="#ffffff26";x.beginPath();x.moveTo(X(i),0);x.lineTo(X(i),H-18);x.stroke();
  x.textAlign="right";x.fillStyle="#8B98A9";x.fillText(`${hhmm(r[0]*1000)}  O ${fp(r[1])}  H ${fp(r[2])}  L ${fp(r[3])}  C ${fp(r[4])}`,W-pad-6,12)}
 $("pair").textContent=t.sym;$("mint").textContent=t.mint;$("mint").title="Solana token address (made up in DEMO)";$("cpx").textContent=fp(last);
 const chg=change1h(t);const cg=$("cchg");cg.textContent=pct(chg)+" 1h";cg.className="num "+(chg>=0?"up":"dn");
 $("csrc").innerHTML='<span class="demo">DEMO</span> synthetic prices'}
function placeMarks(gs){const box=$("marks"),keep=new Set();S.markers=gs;
 for(const g of gs){const key=g.items.map(l=>l.kind).join("|");keep.add(key);let b=[...box.children].find(e=>e.dataset.key===key);
  if(!b){b=document.createElement("button");b.className="mk";b.dataset.key=key;b.type="button";
   ["focus","mouseenter","click"].forEach(ev=>b.addEventListener(ev,()=>showTip(b)));["blur","mouseleave"].forEach(ev=>b.addEventListener(ev,()=>{if(document.activeElement!==b)hideTip()}));box.appendChild(b)}
  const one=g.items.length===1,l0=g.items[0];b.textContent=one?l0.kind:`${g.items.length} lines`;b.style.top=(g.y-9)+"px";b.style.borderColor=one?l0.c:"#8B98A9";b.style.color=one?l0.c:"#E6EDF3";b._items=g.items;
  b.setAttribute("aria-label",(one?"":g.items.length+" lines: ")+g.items.map(l=>`${l.who} ${l.kind} ${fp(l.price)}`).join(", ")+" (demo)")}
 for(const e of [...box.children])if(!keep.has(e.dataset.key))box.removeChild(e);
 const open=document.activeElement&&document.activeElement.parentNode===box?document.activeElement:null;if(open)showTip(open);else if(!gs.length)hideTip()}
function showTip(b){const tip=$("tip"),wrap=b.parentNode.parentNode;
 tip.innerHTML=b._items.map(l=>`<div><span style="color:${l.c}">${l.who}</span> ${l.kind} <b>${fp(l.price)}</b></div>`).join("")+'<div class="dim" style="font-size:10px;margin-top:2px">DEMO</div>';
 tip.style.display="block";const top=b.offsetTop,maxTop=wrap.clientHeight-tip.offsetHeight-4;tip.style.left=(b.offsetLeft+b.offsetWidth+6)+"px";tip.style.top=Math.max(4,Math.min(top,maxTop))+"px"}
function hideTip(){$("tip").style.display="none"}
$("chart").addEventListener("mousemove",e=>{S.hover={x:e.offsetX};drawChart()});$("chart").addEventListener("mouseleave",()=>{S.hover=null;drawChart()});

// ---------- token strip and tabs
function spark(c,data,col){const[x,W,H]=fit(c);x.clearRect(0,0,W,H);if(!data||data.length<2)return;const hi=Math.max(...data),lo=Math.min(...data),r=hi-lo||1;
 x.strokeStyle=col;x.lineWidth=1.3;x.beginPath();data.forEach((v,i)=>{const px=i/(data.length-1)*W,py=2+(hi-v)/r*(H-4);i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
function buildStrip(){if(!S.tokens.length){$("strip").innerHTML='<div class="none">No tracked memecoins yet: waiting for Memecoin Desk data.</div>';$("ttabs").innerHTML="";$("tfs").innerHTML="";return}
 $("strip").innerHTML=S.tokens.map(t=>`<div class="cc" id="cc_${t.mint}" tabindex="0" onclick="pick('${t.mint}')" onkeydown="if(event.key==='Enter')pick('${t.mint}')" title="${t.name} · ${t.mint} (made up)"><span class="sym">${t.sym}<small>${shortMint(t.mint)}</small></span><span class="c" id="ch_${t.mint}"></span><canvas class="spk" id="sp_${t.mint}"></canvas>
 <div class="m"><span id="px_${t.mint}"></span><span id="mc_${t.mint}"></span><span id="lq_${t.mint}"></span><span class="amb">DEMO</span></div></div>`).join("");
 $("ttabs").innerHTML=S.tokens.map(t=>`<button id="tt_${t.mint}" onclick="pick('${t.mint}')" title="${t.mint}">${t.sym}</button>`).join("");
 $("tfs").innerHTML=["1m","5m"].map(f=>`<button id="tf_${f}" onclick="pickTf('${f}')">${f}</button>`).join("")}
// 1h move: one rule for the chart and the strip, whatever timeframe is shown. Reference = the close of the
// last candle that started at least 3600 s before the newest candle (1m series first, 5m if no 1m).
function closeAt(cs,ts){let r=cs[0];for(const c of cs){if(c[0]<=ts)r=c;else break}return r[4]}
function change1h(t){const cs=S.candles[t.mint+"|1m"]||S.candles[t.mint+"|5m"];if(!cs||!cs.length)return 0;return(t.price/closeAt(cs,cs[cs.length-1][0]-3600)-1)*100}
function drawStrip(){for(const t of S.tokens){const cs=S.candles[t.mint+"|1m"],ch=change1h(t);$("cc_"+t.mint).className="cc"+(t.mint===S.sel?" on":"");
 const c=$("ch_"+t.mint);c.textContent=pct(ch)+" 1h";c.className="c "+(ch>=0?"up":"dn");$("px_"+t.mint).textContent=fp(t.price);$("mc_"+t.mint).textContent="mcap "+usdK(t.mcap);$("lq_"+t.mint).textContent="liq "+t.liq+" SOL";
 spark($("sp_"+t.mint),cs.slice(-60).map(r=>r[4]),ch>=0?"#3DDC97":"#FF6B6B")}
 S.tokens.forEach(t=>$("tt_"+t.mint).className=t.mint===S.sel?"on":"");["1m","5m"].forEach(f=>$("tf_"+f)&&($("tf_"+f).className=f===S.tf?"on":""))}
function pick(m){S.sel=m;drawStrip();drawChart()}function pickTf(f){S.tf=f;drawStrip();drawChart()}

function loop(){drawWheel();if(run&&!run.done&&stepIndex()>=STEPS.length)finishRun();if(run&&!run.done)render();CALM?setTimeout(()=>requestAnimationFrame(loop),STEP_S*500):requestAnimationFrame(loop)}
async function boot(){let info={};try{info=await j("/api/info")}catch(e){}S.demo=!!info.demo||P.get("demo")==="1";
 if(matchMedia("(max-width:900px)").matches)$("logbox").open=false;
 if(S.demo){S.tokens=demoTokens();for(const t of S.tokens)for(const f of ["1m","5m"])S.candles[t.mint+"|"+f]=demoCandles(t,f);S.sel=S.tokens[1].mint}
 buildStrip();drawStrip();drawChart();render();requestAnimationFrame(loop);
 // DEMO stays offline however it was opened (--demo or ?demo=1): no Market Mode requests at all.
 if(S.demo)modeOffline();else{loadMode();setInterval(loadMode,10000);setInterval(drawMode,5000)}
 if(S.demo){startRun();setInterval(()=>{if(!run||run.done)startRun()},STEPS.length*STEP_S*1000+1400);
  setInterval(()=>{demoWiggle();manageExits();drawChart();drawStrip();render()},2000)}}
window.addEventListener("resize",()=>{drawChart();drawWheel()});boot();
</script></body></html>
"""

if __name__ == "__main__":
    main()
