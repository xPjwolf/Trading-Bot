"""Trading Desk (desk.py): a view-only page. It serves the page and public market data from a mocked exchange, turns
Coinbase's answers into oldest-first candles and coin info, reuses answers for a few seconds, falls back cleanly when
the exchange can't be reached, refuses every write request, listens on this PC only and writes no files."""
import json, urllib.error, urllib.request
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

srv = desk.start(0, fetch=fake_fetch)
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
check("/ = the desk page", st == 200 and "Trading Desk</div>" in page and hd["Content-Type"].startswith("text/html"))
check("...says plainly that the bots' thinking is an animation, not real decisions",
      "not the bots' real decisions" in page and page.count('class="demo"') >= 5)
check("...overlapping entry/stop labels merge into one counted marker (lines stay at their exact price)",
      "colliding labels merge" in page and "lines`" in page)
check("...motion stops for people who ask for reduced motion", "prefers-reduced-motion" in page)
check("...line labels are real buttons with a spoken label, so keyboard focus or a tap shows each bot, line and price",
      'createElement("button")' in page and "aria-label" in page and '"focus"' in page)
check("...offline quotes are labelled 'Synthetic prices', apart from the Coinbase source and the stale warning",
      "Synthetic prices" in page and "Coinbase · " in page and "Stale Coinbase" in page)
check("...a missing order book reads 'Order book unavailable', never a made-up 50/50", "Order book unavailable" in page and "balance??50" not in page)
check("...the chart and every coin card carry their own source label (no shared timestamp hiding a stale or synthetic part)",
      'srcLabel("c:"' in page and 'id="sr_${c}"' in page and "Mixed sources" in page)
check("...needs nothing from the internet to draw (no outside scripts)", "<script src" not in page and "cdn." not in page)
st, body, _ = get("/api/info")
check("/api/info lists the terminal's coins", st == 200 and [x["coin"] for x in json.loads(body)["coins"]] == desk.coins.ORDER)
st, body, _ = get("/api/market?coin=SOL&tf=1h")
check("/api/market serves candles", st == 200 and json.loads(body)["ok"] and len(json.loads(body)["candles"]) == 6)
st, body, _ = get("/api/tickers")
check("/api/tickers serves every coin", st == 200 and set(json.loads(body)["tickers"]) == set(desk.coins.ORDER))
check("POST / PUT / DELETE are refused (view only)", all(get("/api/tickers", m_)[0] == 405 for m_ in ("POST", "PUT", "DELETE")))
check("unknown address -> 404", get("/api/nothing")[0] == 404)
srv.shutdown(); srv.server_close()
print(f"{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
