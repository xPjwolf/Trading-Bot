"""Trading Desk (desk.py): a view-only page. It serves the page and public market data from a mocked exchange, turns
Coinbase's answers into oldest-first candles and coin info, reuses answers for a few seconds, falls back cleanly when
the exchange can't be reached, refuses every write request, listens on this PC only and writes no files."""
import json, time, urllib.error, urllib.request
import _setup  # noqa: F401  (test guard + repo path)
import desk

R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

calls = []
def fake_fetch(url):
    """Stands in for Coinbase: candles newest-first as [time, low, high, open, close, volume], stats and a book."""
    calls.append(url)
    if "/candles" in url:
        return [[1000 + 60 * i, 9 + i, 12 + i, 10 + i, 11 + i, 5] for i in range(5, -1, -1)]
    if url.endswith("/stats"):
        return {"open": "100", "high": "120", "low": "90", "last": "110", "volume": "2"}
    if "/book" in url:
        return {"bids": [["109.9", "1"], ["100", "50"]], "asks": [["110.1", "3"], ["200", "50"]]}
    raise AssertionError(url)

m = desk.Market(fetch=fake_fetch)
c = m.candles("BTC", "5m")
check("candles come back oldest first as [time, open, high, low, close, volume]",
      c[0] == [1000, 10.0, 12.0, 9.0, 11.0, 5.0] and [r[0] for r in c] == sorted(r[0] for r in c), c[:2])
check("...asked for the right product and timeframe", any("products/BTC-USD/candles?granularity=300" in u for u in calls))
n = len(calls); m.candles("BTC", "5m")
check("a repeat within a few seconds reuses the answer (no second request)", len(calls) == n)
t = m.ticker("ETH")
check("ticker: price, 24h change, range and volume in dollars",
      t["last"] == 110 and abs(t["change"] - 10) < 1e-9 and t["high"] == 120 and t["low"] == 90 and t["volume"] == 220, t)
check("ticker: spread and order-book balance near the price (far orders ignored)",
      abs(t["spread"] - 0.2 / 110 * 100) < 1e-9 and abs(t["balance"] - 109.9 / (109.9 + 330.3) * 100) < 1e-6, t)
check("ticker: a 24h sparkline from hourly closes", t["spark"] == [11.0 + i for i in range(6)])

def no_book(url):
    if "/book" in url:
        raise OSError("book down")
    return fake_fetch(url)
t2 = desk.Market(fetch=no_book).ticker("SOL")
check("stats OK but the order book fails -> price and 24h numbers still show, no spread or bids/asks invented",
      t2["last"] == 110 and "balance" not in t2 and "spread" not in t2, t2)
t3 = desk.Market(fetch=lambda u: {"bids": [], "asks": []} if "/book" in u else fake_fetch(u)).ticker("ZEC")
check("...same for an empty order book", "balance" not in t3 and "spread" not in t3, t3)
t4 = desk.Market(fetch=lambda u: {"bids": [["100", "1"]], "asks": [["100.1", "1"]]} if "/book" in u else fake_fetch(u)).ticker("BTC")
check("...a genuine 50/50 book is kept as 50/50", abs(t4["balance"] - 100 / 200.1 * 100) < 1e-6, t4)

def boom(url):
    raise OSError("offline")
st, d = desk.answer(desk.Market(fetch=boom), "/api/market", {"coin": "BTC", "tf": "5m"})
check("exchange unreachable -> a normal answer with ok=False (page switches to made-up prices)", st == 200 and d["ok"] is False)
st, d = desk.answer(desk.Market(fetch=boom), "/api/tickers", {})
check("...same for the coin bars", st == 200 and d["ok"] is False and d["errors"] == len(desk.coins.ORDER))
st, d = desk.answer(desk.Market(fetch=boom, demo=True), "/api/market", {"coin": "BTC", "tf": "5m"})
check("--demo never contacts the exchange", d.get("demo") is True)
st, d = desk.answer(m, "/api/market", {"coin": "DOGE", "tf": "5m"})
check("unknown coin -> 400", st == 400)

# ---------------------------------------------------------------- live Solana pool charts (GeckoTerminal + DexScreener, mocked)
MA, MB = "SYNTHmintA" + "1" * 34, "SYNTHmintB" + "1" * 34          # made-up token addresses (valid Solana format)
PA, PB = "SYNTHpairA" + "1" * 34, "SYNTHpairB" + "1" * 34          # made-up pool addresses
NOW = [float(int(time.time()))]
dcalls = []
def dex_fetch(url, headers):
    """Stands in for GeckoTerminal and DexScreener with their documented answer shapes."""
    dcalls.append((url, headers))
    if "trending_pools" in url:
        pool = lambda a, m, n: {"id": "solana_" + a, "attributes": {"address": a, "name": n + " / SOL", "base_token_price_usd": "0.0000412",
                                "reserve_in_usd": "84200", "fdv_usd": "412000", "market_cap_usd": None,
                                "price_change_percentage": {"h1": "3.5", "h24": "-12"}, "volume_usd": {"h24": "99000"}},
                                "relationships": {"base_token": {"data": {"id": "solana_" + m, "type": "token"}}}}
        return {"data": [pool(PA, MA, "PEPE"), pool(PB, MB, "PEPE"), pool("not-an-address", MA, "BAD")],
                "included": [{"id": "solana_" + MA, "attributes": {"symbol": "PEPE", "name": "<b>Pepe A</b>"}},
                             {"id": "solana_" + MB, "attributes": {"symbol": "PEPE", "name": "Pepe B"}}]}
    if "/ohlcv/minute" in url:
        t = int(NOW[0]) // 60 * 60
        rows = [[t + 600, 9, 9, 9, 9, 1], [t, 5, 6, 4, 5.5, 10], [t - 60, 4, 5, 3, 4.5, 8], [t - 60, 4, 5, 3, 5.0, 9], [t - 120, 3, 4, 2, 4, 7]]
        return {"data": {"attributes": {"ohlcv_list": rows}}, "meta": {"base": {"symbol": "PEPE"}}}
    pair = lambda a, m, liq: {"chainId": "solana", "dexId": "raydium", "pairAddress": a, "priceUsd": "0.000045", "priceNative": "0.00000021",
                              "baseToken": {"address": m, "symbol": "PEPE", "name": "Pepe"}, "liquidity": {"usd": liq},
                              "fdv": 450000, "marketCap": 440000, "volume": {"h24": 1}, "priceChange": {"h1": 2.0, "h24": 5.0}}
    if "/token-pairs/v1/solana/" in url:
        return [pair(PB, MA, 1000), pair(PA, MA, 90000)] if url.endswith(MA) else []
    if "/latest/dex/pairs/solana/" in url:
        asked = url.rsplit("/", 1)[1].split(",")
        return {"pairs": [pair(a, MA if a == PA else MB, 5000) for a in asked if a in (PA, PB)]}
    raise AssertionError(url)

dx = desk.Dex(fetch=dex_fetch, clock=lambda: NOW[0])
tr = dx.trending()
check("trending pools: keyed by token address, symbol from GeckoTerminal, USD price/liquidity/FDV, bad addresses dropped",
      [p["mint"] for p in tr["pools"]] == [MA, MB] and tr["pools"][0]["symbol"] == "PEPE" and tr["pools"][0]["price_usd"] == 0.0000412
      and tr["pools"][0]["liq_usd"] == 84200 and tr["pools"][0]["mcap_usd"] is None and tr["pools"][0]["chg_h1"] == 3.5, tr["pools"][:1])
check("...two tokens with the same symbol stay separate (different token and pool addresses)",
      len({p["mint"] for p in tr["pools"]}) == 2 and len({p["pool"] for p in tr["pools"]}) == 2)
check("...GeckoTerminal is asked with its pinned API version", dcalls[-1][1].get("Accept") == desk.GT_ACCEPT)
cd = dx.candles(PA, "5m")
check("candles: oldest first, duplicate time keeps the last row, a row from the future is dropped, USD",
      [r[0] for r in cd["candles"]] == sorted(r[0] for r in cd["candles"]) and len(cd["candles"]) == 3
      and cd["candles"][1][4] == 5.0 and cd["unit"] == "USD", cd["candles"])
check("...asked for minute candles, aggregate 5, in USD for the base token",
      "/pools/" + PA + "/ohlcv/minute?aggregate=5&limit=300&currency=usd&token=base" in dcalls[-1][0])
n = len(dcalls); dx.candles(PA, "5m")
check("...a repeat within its cache time makes no new request", len(dcalls) == n)
lv = dx.live([PA, PB])
check("live price: DexScreener answers keyed by pool, USD and SOL price", set(lv["live"]) == {PA, PB} and lv["live"][PA]["price_usd"] == 0.000045
      and lv["live"][PA]["price_sol"] == 0.00000021 and lv["source"] == "DexScreener")
f = dx.find(MA)
check("pasted token address -> its most liquid pool", f and f["pool"] == PA and f["mint"] == MA, f)
f2 = desk.Dex(fetch=dex_fetch).find(PB)
check("pasted pool address -> that pool", f2 and f2["pool"] == PB and f2["mint"] == MB, f2)
check("an address with no pool -> nothing", desk.Dex(fetch=dex_fetch).find("SYNTHnone" + "1" * 35) is None)

# free-API budget, 429 back-off, stale fallback
T = [5000.0]; bcalls = []
def counting(url, headers):
    bcalls.append(url); return {"data": {"attributes": {"ohlcv_list": [[4800, 1, 1, 1, 1, 1]]}}}
bd = desk.Dex(fetch=counting, clock=lambda: T[0])
pools = ["SYNTHbud" + str(i) + "1" * 35 for i in range(2, 10)]
got = [bd.candles(p, "1m") for p in pools[:desk.GT_PER_MIN]]
try:
    bd.candles(pools[desk.GT_PER_MIN], "1m"); over = False
except desk.Busy:
    over = True
check(f"GeckoTerminal budget: at most {desk.GT_PER_MIN} calls a minute, then 'busy' instead of another request",
      over and len(bcalls) == desk.GT_PER_MIN, len(bcalls))
T[0] += 61
old = bd.candles(pools[0], "1m")
check("...after a minute the budget refills", len(bcalls) == desk.GT_PER_MIN + 1 and old["stale"] is False)
T[0] += 61
for p in pools[1:desk.GT_PER_MIN + 1]:
    bd.candles(p, "1m")
again = bd.candles(pools[0], "1m")
check("...budget used up but an older answer exists -> that answer, marked stale (no request)", again["stale"] is True and len(bcalls) == 2 * desk.GT_PER_MIN + 1)
def limited(url, headers):
    bcalls.append(url); raise desk.Busy("429")
T2 = [9000.0]; ld = desk.Dex(fetch=limited, clock=lambda: T2[0]); n = len(bcalls)
st, d = desk.answer_dex(ld, False, "/api/dex/trending", {})
st2, d2 = desk.answer_dex(ld, False, "/api/dex/trending", {})
check("a 429 'too many requests' -> 'busy', and no new request for a minute", d["error"] == "busy" and d2["error"] == "busy" and len(bcalls) == n + 1)

# the /api/dex addresses
st, d = desk.answer_dex(dx, False, "/api/dex/candles", {"pool": "../../etc/passwd", "tf": "1m"})
check("only real Solana addresses ever go into a URL (anything else -> 400, no request)", st == 400)
check("...unknown timeframe -> 400", desk.answer_dex(dx, False, "/api/dex/candles", {"pool": PA, "tf": "1h"})[0] == 400)
check("...more than 10 pools at once -> 400", desk.answer_dex(dx, False, "/api/dex/live", {"pools": ",".join([PA] * 11)})[0] == 400)
check("...a pasted non-address -> 400", desk.answer_dex(dx, False, "/api/dex/find", {"address": "pepe"})[0] == 400)
n = len(dcalls)
check("DEMO never calls GeckoTerminal or DexScreener", desk.answer_dex(dx, True, "/api/dex/trending", {})[1].get("demo") is True and len(dcalls) == n)
check("...an outside API failing -> a normal answer with ok=False",
      desk.answer_dex(desk.Dex(fetch=lambda u, h: (_ for _ in ()).throw(OSError("down"))), False, "/api/dex/trending", {})[1]["ok"] is False)

# ---------------------------------------------------------------- the Memecoin Desk's snapshot file (synthetic files only)
import datetime as _dt, os as _os, tempfile as _tf
SNOW = [float(int(time.time()))]
SD = _tf.mkdtemp(prefix="desk_snapshot_test_")
SF = _os.path.join(SD, "desk_snapshot.json")
def _iso(t):
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def snap_doc(seq=1, age=0, **over):
    now = int(SNOW[0] - age)
    d = {"schema": "memecoin-desk-snapshot", "version": 1, "seq": seq, "generated_utc": _iso(now),
         "source": {"desk": "memecoin-desk", "run_id": "SYNTH-RUN-1"},
         "tokens": [{"mint": MA, "symbol": "PEPE", "verdict": "ELIGIBLE", "pool": PA, "price_sol": {"value": 0.0000412, "as_of": now},
                     "candles": {"1m": {"as_of": now, "rows": [[now - 60, 1, 2, 0.5, 1.5, 3], [now - 120, 1, 1, 1, 1, 1], [now - 60, 1, 2, 0.5, 1.6, 3],
                                                              [now + 3600, 9, 9, 9, 9, 9]]}}},
                    {"mint": MB, "symbol": "PEPE", "verdict": "MAYBE", "candles": {}},
                    {"mint": "bad mint!", "symbol": "BAD"}],
         "agents": [{"name": "HOUND", "status": "working"}, {"name": "LEAD", "status": "dreaming"}, {"name": "NOBODY", "status": "idle"}],
         "events": [{"id": "b", "t": now - 5, "agent": "VAULT", "mint": MB, "kind": "reject", "text": "liquidity 12 SOL < 30 SOL floor"},
                    {"id": "a", "t": now - 5, "agent": "HOUND", "mint": MA, "kind": "observe", "text": "new pool"},
                    {"id": "c", "t": now - 60, "agent": "FLASH", "mint": MA, "kind": "teleport", "text": "?"}],
         "positions": {"as_of": now, "cash_sol": 9.9, "realized_pnl_sol": 0.0,
                       "open": [{"mint": MA, "entry_price_sol": 0.000033, "size_sol": 0.1, "next_tier_pct": 25, "trail_armed": True,
                                 "trail_pct": 20, "stop_price_sol": 0.000033, "unrealized_pnl_sol": 0.0248},
                                {"mint": MB, "entry_price_sol": 0.000001, "trail_pct": 150, "stop_price_sol": -1}], "closed_recent": []},
         "halt": {"halted": False, "reason": None}}
    d.update(over)
    return d
def write_snap(d, raw=None):
    tmp = SF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(raw if raw is not None else json.dumps(d))
    _os.replace(tmp, SF)
sn = desk.Snapshot(SF, clock=lambda: SNOW[0])
r = sn.read()
check("snapshot A1: no file -> 'missing', nothing shown", r == {"ok": False, "state": "missing"}, r)
check("...no --snapshot given -> 'off' (the page waits as before)", desk.Snapshot(None).read()["state"] == "off")
write_snap(snap_doc(seq=5))
r = sn.read(); s = r["snapshot"] if r.get("ok") else {}
check("A2: a valid file is read: header, age, not stale", r["ok"] and r["state"] == "ok" and s["seq"] == 5 and r["age_s"] == 0 and r["stale"] is False, r.get("state"))
check("A3: two tokens with the same symbol stay separate, keyed by address", [t["mint"] for t in s["tokens"]] == [MA, MB])
check("A13: a bad token address is dropped and counted", s["skipped"] == 1 and all(t["symbol"] != "BAD" for t in s["tokens"]))
check("A14: an unknown verdict or status word becomes UNKNOWN / unknown, never passing; unknown agents are dropped",
      s["tokens"][1]["verdict"] == "UNKNOWN" and s["agents"]["LEAD"]["status"] == "unknown" and "NOBODY" not in s["agents"])
c1 = s["tokens"][0]["candles"]["1m"]["rows"]
check("A12: candles sorted oldest first, a repeated time keeps the last row, a future row dropped",
      [x[0] for x in c1] == [int(SNOW[0]) - 120, int(SNOW[0]) - 60] and c1[1][4] == 1.6, c1)
check("A8: a token with no candles keeps its other fields (no made-up chart)", s["tokens"][1]["candles"] == {})
check("...events sorted by time then id; unknown kinds kept as 'other'", [e["id"] for e in s["events"]] == ["c", "a", "b"] and s["events"][0]["kind"] == "other")
check("...positions in SOL with the exit plan fields", s["positions"]["open"][0]["entry_price_sol"] == 0.000033 and s["positions"]["open"][0]["trail_armed"] is True)
check("...each position's own trail % and stop price come through; impossible ones are dropped (the screen then uses 20%)",
      s["positions"]["open"][0]["trail_pct"] == 20 and s["positions"]["open"][0]["stop_price_sol"] == 0.000033
      and s["positions"]["open"][1]["trail_pct"] is None and s["positions"]["open"][1]["stop_price_sol"] is None)
write_snap(None, raw="{half a file")
r = sn.read()
check("A6: an unreadable file after a good one -> last good kept, marked stale with the reason",
      r["ok"] and r["snapshot"]["seq"] == 5 and r["stale"] is True and "couldn't be read" in r["why"], r.get("why"))
write_snap(snap_doc(seq=4))
r = sn.read()
check("A11: a lower seq is ignored, the previous one kept", r["snapshot"]["seq"] == 5 and "older" in r["why"])
write_snap(snap_doc(seq=9, age=30))
r = sn.read()
check("...an earlier write time is ignored too, even with a higher seq", r["snapshot"]["seq"] == 5 and "older" in r["why"])
write_snap(snap_doc(seq=6, version=2))
r = sn.read()
check("A4: version 2 -> 'unsupported', nothing from it", r == {"ok": False, "state": "unsupported", "detail": "format version 2"}, r)
write_snap(snap_doc(seq=6, schema="something-else"))
check("A5: wrong schema -> 'unsupported'", sn.read()["state"] == "unsupported")
d7 = snap_doc(seq=7); del d7["positions"]; del d7["events"]
write_snap(d7)
r = sn.read()
check("A7: missing sections are listed and left empty; the rest is still served",
      r["ok"] and r["snapshot"]["positions"] is None and r["snapshot"]["events"] is None and r["snapshot"]["missing"] == ["events", "positions"]
      and len(r["snapshot"]["tokens"]) == 2, r["snapshot"]["missing"])
SNOW[0] += 180
r = sn.read()
check("A9: a 3-minute-old file is marked stale with its age", r["stale"] is True and r["age_s"] == 180)
SNOW[0] -= 180
_os.remove(SF)
r = sn.read()
check("...the file disappearing after a good one -> last good, marked stale", r["ok"] and r["stale"] is True and "gone" in r["why"])
with open(SF, "wb") as f:
    f.write(b" " * (desk.SNAP_MAX_BYTES + 1))
check("...an oversized file is refused (last good kept)", sn.read()["snapshot"]["seq"] == 7)
_os.remove(SF)
st, d = desk.answer(desk.Market(fetch=boom, demo=True, snap=desk.Snapshot(SF)), "/api/desk", {})
check("A15: DEMO never reads the desk file", d.get("demo") is True)
check("A16: the reader opens the file read-only and never writes it",
      'open(self.path, "rb")' in open(desk.__file__, encoding="utf-8").read() and "SNAP_SCHEMA" in open(desk.__file__, encoding="utf-8").read())
write_snap(snap_doc(seq=11))

srv = desk.start(0, fetch=fake_fetch, dex_fetch=dex_fetch, snapshot=SF)
port = srv.server_address[1]
check("listens on this PC only (127.0.0.1)", srv.server_address[0] == "127.0.0.1" and port > 0)
def get(path, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=b"" if method != "GET" else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, "", e.headers
st, page, hd = get("/")
check("/ = the desk page", st == 200 and "Trading Desk <small>Memecoin Desk</small>" in page and hd["Content-Type"].startswith("text/html"))
roster = ["LEAD", "HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "CASHOUT", "ECHO", "CHIEF"]
check("...the wheel uses the Memecoin Desk roster (LEAD + 8 bots), not the old terminal.py bots",
      all(f'"{n}"' in page for n in roster) and not any(f'"{n}"' in page for n in ("VWAP", "PROJECT", "SMART", "TREND", "FLOOR", "LEARN", "AMD")))
check("...the normal view waits for the desk instead of inventing activity, balance or charts",
      "Waiting for Memecoin Desk data" in page and "No Memecoin Desk activity yet." in page and "No tracked memecoins yet" in page
      and "if(S.demo){startRun()" in page)
check("...no BTC/USD or major-coin chart defaults; BTC/SOL appear only as the Market Mode reading",
      "BTC/USD" not in page and 'S.coin="BTC"' not in page and "/api/market" not in page and "/api/tickers?coins=BTC,SOL" in page)
check("...tokens are identified by their Solana address (made up and labelled in DEMO), so tickers can't collide",
      "S.candles[t.mint+" in page and "Solana token address (made up in DEMO)" in page)
check("...the workflow shows the desk's steps, with only steps 1, 4 and 8 built (the rest marked planned)",
      page.count("built:1}") == 3 and '"planned"' in page and "UNKNOWN never passes" in page)
check("...exits are CASHOUT's: take-profit tiers +25/+60/+120% and a 20% trail armed at +25%",
      "TIERS=[25,60,120],TRAIL_ARM=25,TRAIL=20,SIZE=0.1,MAX_OPEN=3" in page)
check("...every simulated part is labelled DEMO, and the DEMO note says it is all made up",
      page.count('class="demo"') >= 5 and "is made up to preview the layout" in page)
check("...line labels are real buttons with a spoken label; colliding labels merge into one counted button",
      'createElement("button")' in page and "aria-label" in page and '"focus"' in page and "lines`" in page)
check("...DEMO stays offline however it is opened (--demo or ?demo=1): Market Mode is only polled outside DEMO",
      "if(S.demo)modeOffline();else{loadMode();setInterval(loadMode,10000)" in page and "offline in DEMO" in page
      and page.count("loadMode();") == 1 and page.count("setInterval(loadMode") == 1)
check("...the chart and the strip share one 1h rule, keyed on a 3600 s timestamp, not a candle count",
      "cs[cs.length-1][0]-3600" in page and page.count("change1h(t)") >= 3 and "cs.length-60)][4]" not in page)
check("...marker buttons are reconciled in place on redraw (only cleared when the chart is empty), so focus survives",
      page.count("placeMarks([])") == 1 and "if(!cs){placeMarks([])" in page)
check("...motion follows reduced-motion (still states, no frame loop)", "prefers-reduced-motion" in page and "CALM?setTimeout" in page)
check("...the desktop chart plot including volume is 400 px", ".cwrap{position:relative;height:400px" in page)
check("...needs nothing from the internet to draw (no outside scripts)", "<script src" not in page and "cdn." not in page)
check("...live view: GeckoTerminal candles + DexScreener price come through this server only, never from the page itself",
      "startLive()" in page and "api.geckoterminal" not in page and "api.dexscreener" not in page and "/api/dex/candles?pool=" in page)
check("...live view starts only outside DEMO, labels LIVE vs DEMO, credits both sources, and escapes names from outside APIs",
      "setInterval(drawMode,5000);startLive()}" in page and '<span class="live">LIVE</span>' in page and "geckoterminal.com" in page
      and "dexscreener.com" in page and "${esc(t.sym)}" in page and "${esc(t.name)}" in page)
check("...a pasted address is checked as a Solana address on the page too; repeated symbols get the address in their tab",
      'id="findIn"' in page and "B58.test(a)" in page and "x.sym===t.sym).length>1" in page)
check("...a late, older live answer never overwrites a newer one", "if(at<S.liveAt)return" in page)
check("...desk data: polled only outside DEMO; desk tokens first (DESK), prices in SOL; missing parts say 'not provided'",
      "loadDesk();setInterval(loadDesk,5000)" in page and '<span class="dsk">DESK</span>' in page and 'unitOf=t=>t&&t.desk?"SOL":"USD"' in page
      and "not provided by the desk" in page and "No candles for this token" in page and "can't read the desk's data" in page and "HALTED" in page)
check("...status bar: six boxes (Run, Safety, Feed, Network, Alarms, P&L) with dots; coin details behind a Details toggle",
      all(f'box("{k}"' in page for k in ("Run", "Safety", "Feed", "Network", "Alarms", "P&L")) and 'id="detBtn"' in page
      and '<div class="in" id="strip" hidden>' in page and 'aria-expanded' in page)
check("...scouted sidebar: coins the desk observed in the last 15 min; without desk data it says it is showing trending pools",
      'id="scout"' in page and 'e.kind==="observe"&&now-e.t<=900' in page and "trending (no desk data)" in page)
check("...the trail line uses each position's own trail % (20% when the desk doesn't say); a break-even stop is drawn",
      "o.trail??TRAIL" in page and "trailing exit ${trl(o)}%" in page and "break-even stop" in page)
st, body, _ = get("/api/info")
check("/api/info lists the coins the server can price", st == 200 and [x["coin"] for x in json.loads(body)["coins"]] == desk.coins.ORDER)
st, body, _ = get("/api/market?coin=SOL&tf=1h")
check("/api/market serves candles", st == 200 and json.loads(body)["ok"] and len(json.loads(body)["candles"]) == 6)
st, body, _ = get("/api/tickers")
check("/api/tickers serves every coin", st == 200 and set(json.loads(body)["tickers"]) == set(desk.coins.ORDER))
st, body, _ = get("/api/tickers?coins=BTC,SOL")
check("/api/tickers?coins=BTC,SOL serves only the Market Mode coins", st == 200 and set(json.loads(body)["tickers"]) == {"BTC", "SOL"})
check("/api/tickers?coins=DOGE -> 400", get("/api/tickers?coins=DOGE")[0] == 400)
check("POST / PUT / DELETE are refused (view only)", all(get("/api/tickers", m_)[0] == 405 for m_ in ("POST", "PUT", "DELETE")))
st, body, _ = get("/api/dex/trending")
check("/api/dex/trending serves the trending pools", st == 200 and len(json.loads(body)["pools"]) == 2)
st, body, _ = get(f"/api/dex/candles?pool={PA}&tf=1m")
check("/api/dex/candles serves candles", st == 200 and json.loads(body)["ok"] and json.loads(body)["candles"])
check("/api/dex/live with a bad address -> 400", get("/api/dex/live?pools=abc")[0] == 400)
st, body, _ = get("/api/desk")
check("/api/desk serves the desk's snapshot", st == 200 and json.loads(body)["snapshot"]["seq"] == 11)
check("unknown address -> 404", get("/api/nothing")[0] == 404)
srv.shutdown(); srv.server_close()
print(f"{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
