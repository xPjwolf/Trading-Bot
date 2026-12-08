"""Faster switching: the terminal keeps browser connections open (HTTP/1.1 keep-alive), the page can ask for only
the candles newer than the ones it remembers (?since=), and the page remembers charts it has shown and asks for the
futures panels' data at the same time as the candles."""
import http.client, json, threading, time; import _setup
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

# a terminal with practice candles in memory, on a spare port (no data folder, no exchanges, no workers)
df = _setup.practice_candles(days=20)[_setup.fc.COLUMNS].reset_index(drop=True)
with T.LOCK:
    T.COIN["BTC"]["candles"]["5m"] = df
srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
def get(path):
    conn.request("GET", path)
    r = conn.getresponse()
    return r, r.read()

r1, b1 = get("/api/candles?tf=5m&tail=3000&coin=BTC")
sock1 = conn.sock
r2, b2 = get("/api/candles?tf=5m&tail=3&coin=BTC")
check("replies say how long they are (needed to reuse the connection)", r1.getheader("Content-Length") == str(len(b1)))
check("the same connection is reused for the next request (keep-alive)", sock1 is not None and conn.sock is sock1 and r2.status == 200)
full = json.loads(b1)
check("full load = newest 3000 candles", len(full) == 3000 and full[-1][0] == int(df["timestamp"].iloc[-1]))

last = full[-10][0]
r3, b3 = get(f"/api/candles?tf=5m&since={last}&tail=3000&coin=BTC")
newer = json.loads(b3)
check("since= returns only candles from that time on", len(newer) == 10 and newer[0][0] == last and newer == full[-10:], len(newer))
r4, b4 = get(f"/api/candles?tf=5m&since={int(df['timestamp'].iloc[-1]) + 1}&tail=3000&coin=BTC")
check("since= after the newest candle -> nothing", json.loads(b4) == [])
r5, b5 = get(f"/api/candles?tf=5m&since=0&tail=3000&coin=BTC")
check("since= far back is still capped at 3000 (page then redraws in full)", len(json.loads(b5)) == 3000)
r6, b6 = get("/api/candles?tf=1h&since=0&tail=3000&coin=BTC")
check("since= on a timeframe with no candles -> empty, not an error", r6.status == 200 and json.loads(b6) == [])

r7, b7 = get("/api/nothing-here")
check("unknown page -> 404 (connection then closes cleanly)", r7.status == 404)
conn.close()
conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
r8, b8 = get("/api/candles?tf=5m&tail=3&coin=BTC")
check("a new connection still works after a 404", r8.status == 200 and len(json.loads(b8)) == 3)

# a request that fails mid-way must not leave the connection in a broken state
orig = T.summary
T.summary = lambda *a, **k: 1 / 0
r9, b9 = get("/api/summary?coin=BTC")
check("a failing request -> clear error with its length", r9.status == 500 and "ZeroDivisionError" in json.loads(b9)["error"]
      and r9.getheader("Content-Length") == str(len(b9)))
T.summary = orig
conn.close()

# timing: 50 small requests over one kept-open connection vs a new connection each time
conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
t = time.time()
for _ in range(50): get("/api/candles?tf=5m&tail=3&coin=BTC")
reuse = time.time() - t
conn.close()
t = time.time()
for _ in range(50):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10); c.request("GET", "/api/candles?tf=5m&tail=3&coin=BTC")
    c.getresponse().read(); c.close()
fresh = time.time() - t
print(f"     50 requests: {reuse*1000:.0f} ms reusing one connection, {fresh*1000:.0f} ms opening a new one each time")
check("kept-open connection answers quickly (no ~40ms wait per reply)", reuse < 1.0, f"{reuse:.2f}s for 50")
srv.shutdown()

# ---------- page side ----------
src = open(_setup.ROOT / "terminal.py").read()
page = T.PAGE
check("page remembers charts per coin + timeframe", "const chartCache = new Map()" in page and "key = myCoin + '|' + myTf" in page)
check("remembered chart is drawn first, then only newer candles are fetched", "drawAll(c.rows);" in page and "&since=${" in page)
check("remembered charts expire after 30 minutes", "CACHE_MS = 30 * 60 * 1000" in page)
check("half-downloaded history is never remembered", "if (lastLoading) forgetCoin(myCoin)" in page and "!lastLoading) chartCache.set" in page)
check("futures panels are asked for together with the candles (coin switch, timeframe switch, page open)",
      page.count("prefetchFutures();") == 3)
for u in ("futvol", "liq", "funding", "oi"):
    check(f"{u} panel uses the answer already on its way", f"await getEarly('/api/{u}?tf=' + tf + cq())" in page)
print(f"\n{sum(R)}/{len(R)} passed")
sys_exit = 0 if all(R) else 1
raise SystemExit(sys_exit)
