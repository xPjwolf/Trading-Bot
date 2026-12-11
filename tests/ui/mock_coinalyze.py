import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import json, math, time, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
CALLS=[]
REJECT_FIRST=[0]   # simulate a brand-new key that isn't active yet
RATE_LIMIT_ONCE=[False]
EXCH=[{"name":"Binance","code":"A"},{"name":"Bybit","code":"6"},{"name":"OKX","code":"3"},{"name":"Deribit","code":"2"},{"name":"Kraken","code":"K"}]
MKTS=[
 {"symbol":"BTCUSDT_PERP.A","exchange":"A","base_asset":"BTC","quote_asset":"USDT","is_perpetual":True,"margined":"STABLE","oi_lq_vol_denominated_in":"BASE_ASSET"},
 {"symbol":"BTCUSD_PERP.A","exchange":"A","base_asset":"BTC","quote_asset":"USD","is_perpetual":True,"margined":"COIN","oi_lq_vol_denominated_in":"QUOTE_ASSET"},
 {"symbol":"BTCUSDT.6","exchange":"6","base_asset":"BTC","quote_asset":"USDT","is_perpetual":True,"margined":"STABLE","oi_lq_vol_denominated_in":"BASE_ASSET"},
 {"symbol":"BTCUSDT_PERP.3","exchange":"3","base_asset":"BTC","quote_asset":"USDT","is_perpetual":True,"margined":"STABLE","oi_lq_vol_denominated_in":"BASE_ASSET"},
 {"symbol":"BTC-PERPETUAL.2","exchange":"2","base_asset":"BTC","quote_asset":"USD","is_perpetual":True,"margined":"COIN","oi_lq_vol_denominated_in":"QUOTE_ASSET"},
 {"symbol":"ETHUSDT_PERP.A","exchange":"A","base_asset":"ETH","quote_asset":"USDT","is_perpetual":True,"margined":"STABLE","oi_lq_vol_denominated_in":"BASE_ASSET"},
 {"symbol":"BTCUSDT_250328.A","exchange":"A","base_asset":"BTC","quote_asset":"USDT","is_perpetual":False,"margined":"STABLE","oi_lq_vol_denominated_in":"BASE_ASSET"}]
BASEOI={"BTCUSDT_PERP.A":9e9,"BTCUSD_PERP.A":4e9,"BTCUSDT.6":6e9,"BTCUSDT_PERP.3":3e9,"BTC-PERPETUAL.2":2e9}
VOLBTC={'BTCUSDT_PERP.A':100,'BTCUSD_PERP.A':20,'BTCUSDT.6':50,'BTCUSDT_PERP.3':30,'BTC-PERPETUAL.2':10}
QUOTE={'BTCUSD_PERP.A','BTC-PERPETUAL.2'}
LIQ={'BTCUSDT_PERP.A':(1000,500),'BTCUSD_PERP.A':(200,100),'BTCUSDT.6':(600,300),'BTCUSDT_PERP.3':(300,150),'BTC-PERPETUAL.2':(100,50)}
FUND={'BTCUSDT_PERP.A':0.0001,'BTCUSD_PERP.A':0.00005,'BTCUSDT.6':0.0002,'BTCUSDT_PERP.3':-0.0001,'BTC-PERPETUAL.2':0.0003}
STEP={"1min":60,"5min":300,"1hour":3600,"daily":86400}
def val(sym,t): return BASEOI[sym]*(1+0.03*math.sin(t/20000)+0.01*math.sin(t/1700))
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        u=urlparse(self.path); q={k:v[0] for k,v in parse_qs(u.query).items()}
        CALLS.append((time.time(),u.path,q.get('symbols','')))
        if self.headers.get('api_key')=='good-key' and REJECT_FIRST[0]>0:
            REJECT_FIRST[0]-=1; self.send_response(401); self.end_headers(); self.wfile.write(b'{"message":"Invalid API key"}'); return
        if u.path.endswith('/open-interest-history') and q.get('interval')=='1hour' and RATE_LIMIT_ONCE[0]:
            RATE_LIMIT_ONCE[0]=False; self.send_response(429); self.send_header('Retry-After','3'); self.end_headers(); return
        if self.headers.get('api_key')!='good-key' or q.get('api_key')!='good-key':
            self.send_response(401); self.end_headers(); self.wfile.write(b'{"message":"Invalid API key"}'); return
        if u.path.endswith('/exchanges'): body=EXCH
        elif u.path.endswith('/future-markets'): body=MKTS
        elif u.path.endswith('/open-interest-history'):
            st=STEP[q['interval']]; f=int(q['from']); to=int(q['to']); body=[]
            for sym in q['symbols'].split(','):
                t0=max(f, to-1500*st); t0=t0-t0%st
                body.append({"symbol":sym,"history":[{"t":t,"o":val(sym,t),"h":val(sym,t),"l":val(sym,t),"c":val(sym,t)} for t in range(t0,to+1,st)]})
        elif u.path.endswith('/liquidation-history'):
            st=STEP[q['interval']]; f=int(q['from']); to=int(q['to']); body=[]
            for sym in q['symbols'].split(','):
                t0=max(f, to-1500*st); t0=t0-t0%st
                body.append({"symbol":sym,"history":[{"t":t,"l":LIQ[sym][0]*st/60,"s":LIQ[sym][1]*st/60} for t in range(t0,to+1,st)]})
        elif u.path.endswith('/funding-rate-history'):
            st=STEP[q['interval']]; f=int(q['from']); to=int(q['to']); body=[]
            for sym in q['symbols'].split(','):
                t0=max(f, to-1500*st); t0=t0-t0%st; r=FUND[sym]
                body.append({"symbol":sym,"history":[{"t":t,"o":r,"h":r,"l":r,"c":r} for t in range(t0,to+1,st)]})
        elif u.path.endswith('/ohlcv-history'):
            st=STEP[q['interval']]; f=int(q['from']); to=int(q['to']); body=[]
            for sym in q['symbols'].split(','):
                t0=max(f, to-1500*st); t0=t0-t0%st; hist=[]
                for t in range(t0,to+1,st):
                    vbtc=VOLBTC[sym]*st/60; c=91000.0
                    v = vbtc*c if sym in QUOTE else vbtc
                    hist.append({"t":t,"o":c,"h":c,"l":c,"c":c,"v":v,"bv":v*0.55,"tx":1,"btx":1})
                body.append({"symbol":sym,"history":hist})
        else: self.send_response(404); self.end_headers(); return
        data=json.dumps(body).encode(); self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(data)
def start():
    srv=ThreadingHTTPServer(('127.0.0.1',8899),H); threading.Thread(target=srv.serve_forever,daemon=True).start(); return srv
