"""desk.py - the Trading Desk: a modern, view-only screen for the Memecoin Desk (Grok's LEAD and its 8 bots).

    python desk.py            # opens http://localhost:8810: the normal view ("Waiting for Memecoin Desk data")
    python desk.py --demo     # DEMO view: made-up memecoins and a made-up run of the desk's workflow, no internet
    python desk.py --no-open  # don't open the browser

What it shows: a wheel with LEAD in the middle and the 8 Memecoin Desk bots around it (HOUND, VAULT, FLASH,
CASHOUT, ALARM, SHADOW, ECHO, CHIEF), the desk's workflow steps, a memecoin candle chart with the paper entry,
take-profit tiers and trailing exit, a desk log, paper entries, and a strip of tracked tokens (each with its
Solana token address, so tickers can't collide). Market Mode at the top is BTC and SOL from Coinbase's public prices.

Live market charts (normal view): Solana pools trending on GeckoTerminal, 1m/5m candle history from GeckoTerminal and
the live price from DexScreener moving the newest candle, in USD. Paste a token or pool address to chart any Solana
pool. Both APIs are free and keyless; answers are cached and each API has a per-minute budget (stale answers are
shown marked, never invented).

The desk's own data:  python desk.py --snapshot /path/to/desk_snapshot.json
Grok's Memecoin Desk writes that one file (format "memecoin-desk-snapshot" version 1, written atomically). The page
then shows the desk's tokens first (DESK, prices in SOL), the bots' status on the wheel, the desk log, paper entries
and P&L, and the entry / take-profit / trailing-exit lines on the chart. A missing, unreadable, older or
wrong-version file never shows made-up data: the page waits, keeps the last good file marked stale, or says the
format isn't supported.

View only, on purpose:
- Without --snapshot (or before the desk writes the file) the desk panels stay empty and nothing is simulated.
- The DEMO view's tokens, addresses, prices, decisions and paper trades are all made up and labelled DEMO. DEMO
  makes no outside requests at all.
- It reads only public market data (Coinbase BTC/SOL, GeckoTerminal, DexScreener; no keys, no account), writes no
  files, never touches data/, the paper accounts or any bot, listens on this PC only (127.0.0.1) and answers GET
  requests only. Only valid Solana addresses are ever put into an outside URL.
"""
import argparse
import datetime
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import coins
import desk_feed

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

    def __init__(self, fetch=None, demo=False, dex=None, snap=None, feed=None):
        self.fetch = fetch or self._fetch
        self.demo = demo
        self._cache, self._lock = {}, threading.Lock()
        self.dex = dex or Dex()
        self.feed = feed
        self.snap = snap or Snapshot()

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


# ---------------------------------------------------------------- live Solana pool charts (free, keyless, read only)
GT = "https://api.geckoterminal.com/api/v2"       # GeckoTerminal: candle history and trending pools (free, no key)
DS = "https://api.dexscreener.com"                 # DexScreener: the live price that moves the newest candle (free)
GT_ACCEPT = "application/json;version=20230302"    # GeckoTerminal asks callers to pin the API version
DEX_TTL = {"trending": 300, "1m": 60, "5m": 120, "live": 4, "find": 600}   # seconds an answer is reused
GT_PER_MIN, DS_PER_MIN = 6, 60                     # stay well under the free limits (GeckoTerminal: 5-30/min)
DEX_TF = {"1m": 1, "5m": 5}                        # GeckoTerminal minute candles, aggregate 1 or 5
MAX_POOLS = 10
B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")  # a Solana address; anything else is refused before any fetch


def is_address(s):
    return isinstance(s, str) and bool(B58.match(s))


class Busy(desk_feed.RateLimited):
    """A free API's per-minute budget is used up (or it said 429) and nothing is cached yet."""

    def __init__(self, msg="", retry_after=None):
        super().__init__(retry_after)


def _num(v):
    try:
        f = float(v)
        return f if f == f else None               # NaN -> None
    except (TypeError, ValueError):
        return None


class Dex:
    """Live charts for Solana pools from two free public APIs, with no keys and no account:
    GeckoTerminal for 1m/5m candle history and trending pools, DexScreener for the live price.
    Every answer is cached and each API has a per-minute budget; when the budget is used up the last answer is
    served marked stale. Only valid Solana addresses are ever put in a URL. fetch(url, headers) -> parsed JSON."""

    def __init__(self, fetch=None, clock=time.time):
        self.fetch = fetch or self._fetch
        self.clock = clock
        self._cache, self._calls, self._lock = {}, {"gt": [], "ds": []}, threading.Lock()
        self._blocked = {"gt": 0.0, "ds": 0.0}

    @staticmethod
    def _fetch(url, headers):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise Busy("429", desk_feed.retry_after_s(e.headers.get("Retry-After"), time.time())) from e
            raise

    def _get(self, api, ttl_key, url):
        """(data, fetched_at, stale). Fresh cache first; then the API if its budget allows; then stale cache."""
        now = self.clock()
        with self._lock:
            hit = self._cache.get(url)
            if hit and now - hit[0] < DEX_TTL[ttl_key]:
                return hit[1], hit[0], False
            calls = self._calls[api] = [t for t in self._calls[api] if now - t < 60]
            ok = now >= self._blocked[api] and len(calls) < (GT_PER_MIN if api == "gt" else DS_PER_MIN)
            if ok:
                calls.append(now)
        if not ok:
            if hit:
                return hit[1], hit[0], True
            raise Busy(api)
        try:
            data = self.fetch(url, {"Accept": GT_ACCEPT} if api == "gt" else {"Accept": "application/json"})
        except Busy:
            with self._lock:
                self._blocked[api] = now + 60      # back off for a minute after a 429
            if hit:
                return hit[1], hit[0], True
            raise
        except Exception:                          # noqa: BLE001
            if hit:
                return hit[1], hit[0], True
            raise
        with self._lock:
            self._cache[url] = (now, data)
        return data, now, False

    def trending(self):
        """Up to 10 trending Solana pools: pool and token addresses, symbol, USD price, liquidity, FDV, changes."""
        d, at, stale = self._get("gt", "trending", f"{GT}/networks/solana/trending_pools?include=base_token&page=1")
        names = {i.get("id"): (i.get("attributes") or {}) for i in d.get("included") or []}
        out = []
        for p in d.get("data") or []:
            a = p.get("attributes") or {}
            rel = ((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}
            mint = str(rel.get("id", "")).split("_", 1)[-1]
            pool = a.get("address")
            if not (is_address(mint) and is_address(pool)):
                continue
            tok = names.get(rel.get("id"), {})
            chg, vol = a.get("price_change_percentage") or {}, a.get("volume_usd") or {}
            out.append(dict(pool=pool, mint=mint, symbol=str(tok.get("symbol") or str(a.get("name", "?")).split(" / ")[0])[:16],
                            name=str(tok.get("name") or a.get("name") or "")[:40], price_usd=_num(a.get("base_token_price_usd")),
                            liq_usd=_num(a.get("reserve_in_usd")), fdv_usd=_num(a.get("fdv_usd")), mcap_usd=_num(a.get("market_cap_usd")),
                            chg_h1=_num(chg.get("h1")), chg_h24=_num(chg.get("h24")), vol_h24=_num(vol.get("h24"))))
            if len(out) >= MAX_POOLS:
                break
        return dict(pools=out, as_of=int(at), stale=stale, source="GeckoTerminal")

    def candles(self, pool, tf, unit="usd"):
        """Oldest-first [time_s, open, high, low, close, volume] for one pool's base token, in USD, or with unit="sol"
        in the pool's quote token (SOL for the SOL pools the desk trades)."""
        d, at, stale = self._get("gt", tf, f"{GT}/networks/solana/pools/{pool}/ohlcv/minute"
                                           f"?aggregate={DEX_TF[tf]}&limit=300&currency={'token' if unit == 'sol' else 'usd'}&token=base")
        rows = ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        seen = {}
        for r in rows:
            if isinstance(r, list) and len(r) >= 6:
                v = [_num(x) for x in r[:6]]
                if None not in v and v[0] > 0:
                    seen[int(v[0])] = [int(v[0])] + v[1:]      # duplicates: the last one wins
        out = [seen[k] for k in sorted(seen) if k <= at + 60]  # oldest first, nothing from the future
        return dict(pool=pool, tf=tf, candles=out, as_of=int(at), stale=stale, source="GeckoTerminal", unit=unit.upper())

    @staticmethod
    def _pair(p):
        b, liq, vol, chg = p.get("baseToken") or {}, p.get("liquidity") or {}, p.get("volume") or {}, p.get("priceChange") or {}
        return dict(pool=p.get("pairAddress"), mint=b.get("address"), symbol=str(b.get("symbol") or "?")[:16],
                    name=str(b.get("name") or "")[:40], dex=str(p.get("dexId") or "")[:20],
                    price_usd=_num(p.get("priceUsd")), price_sol=_num(p.get("priceNative")),
                    liq_usd=_num(liq.get("usd")), fdv_usd=_num(p.get("fdv")), mcap_usd=_num(p.get("marketCap")),
                    vol_h24=_num(vol.get("h24")), chg_h1=_num(chg.get("h1")), chg_h24=_num(chg.get("h24")))

    def live(self, pools):
        """The latest DexScreener price for up to 10 pools, keyed by pool address."""
        d, at, stale = self._get("ds", "live", f"{DS}/latest/dex/pairs/solana/{','.join(sorted(pools))}")
        got = d.get("pairs") or ([d["pair"]] if d.get("pair") else [])
        out = {}
        for p in got:
            x = self._pair(p)
            if x["pool"] in pools and is_address(x["mint"] or ""):
                out[x["pool"]] = x
        return dict(live=out, as_of=int(at), stale=stale, source="DexScreener")

    def find(self, address):
        """A pasted address -> its most liquid Solana pool (a token address), or that pool (a pool address)."""
        d, at, _ = self._get("ds", "find", f"{DS}/token-pairs/v1/solana/{address}")
        pairs = [self._pair(p) for p in (d if isinstance(d, list) else []) if p.get("chainId", "solana") == "solana"]
        pairs = [p for p in pairs if p["mint"] == address and is_address(p["pool"] or "")]
        if not pairs:
            d, at, _ = self._get("ds", "find", f"{DS}/latest/dex/pairs/solana/{address}")
            got = d.get("pairs") or ([d["pair"]] if d.get("pair") else [])
            pairs = [self._pair(p) for p in got]
            pairs = [p for p in pairs if p["pool"] == address and is_address(p["mint"] or "")]
        if not pairs:
            return None
        best = max(pairs, key=lambda p: p["liq_usd"] or 0)
        return dict(best, as_of=int(at), source="DexScreener")


def answer_dex(dex, demo, path, query, feed=None):
    """(status, dict) for the /api/dex/... addresses. DEMO never calls out."""
    if demo:
        return 200, dict(ok=False, demo=True)
    try:
        if path == "/api/dex/trending":
            tr = dex.trending()
            if feed is not None:
                for p in tr["pools"][:5]:
                    feed.want(p["mint"], p["pool"], "usd", 2)
            return 200, dict(ok=True, **tr)
        if path == "/api/dex/candles":
            pool, tf, unit = query.get("pool", ""), query.get("tf", "1m"), query.get("unit", "usd")
            mint = query.get("mint", pool)
            if not is_address(pool) or not is_address(mint) or tf not in desk_feed.INTERVALS or unit not in ("usd", "sol"):
                return 400, dict(ok=False, error="bad pool address, token address, timeframe or unit")
            if feed is None:
                if tf not in DEX_TF:
                    return 400, dict(ok=False, error="bad timeframe")
                return 200, dict(ok=True, **dex.candles(pool, tf, unit))
            v = feed.view(mint, pool, unit, tf, priority=0)       # reads the shared store; the feed's loop fetches
            return 200, dict(ok=True, pool=pool, tf=tf, candles=[b[:6] for b in v["bars"]], kinds=[b[6] for b in v["bars"]],
                             sampled=v["sampled"], gaps=v["gaps"], state="ready" if v["backfilled"] else "loading",
                             as_of=int(v["last_fetch"]), stale=v["stale"], lag_s=v["lag_s"], source=v["source"],
                             unit=unit.upper(), v_unit=v["v_unit"], migration=v["migration"])
        if path == "/api/feed/health" and feed is not None:
            return 200, dict(ok=True, **feed.health())
        if path == "/api/dex/live":
            pools = [p for p in query.get("pools", "").split(",") if p]
            if not pools or len(pools) > MAX_POOLS or not all(is_address(p) for p in pools):
                return 400, dict(ok=False, error="give 1 to 10 pool addresses")
            return 200, dict(ok=True, **dex.live(pools))
        if path == "/api/dex/find":
            a = query.get("address", "").strip()
            if not is_address(a):
                return 400, dict(ok=False, error="not a Solana address")
            hit = dex.find(a)
            return 200, (dict(ok=True, **hit) if hit else dict(ok=False, error="no Solana pool found for that address"))
    except Busy:
        return 200, dict(ok=False, error="busy", detail="free data limit reached; retrying shortly")
    except Exception as e:                         # noqa: BLE001
        return 200, dict(ok=False, error=type(e).__name__)
    return 404, dict(ok=False, error="not found")


# ---------------------------------------------------------------- the Memecoin Desk's own data (read-only snapshot file)
# Grok's desk writes one file, desk_snapshot.json, atomically (write .tmp, fsync, rename). This page only reads it.
# Format: docs/ARCHITECTURE.md (desk.py row) and the data-handoff design. Prices in SOL per token, times unix s UTC.
SNAP_SCHEMA, SNAP_VERSION = "memecoin-desk-snapshot", 1
SNAP_STALE_S, SNAP_MAX_BYTES, SNAP_FUTURE_S = 120, 5_000_000, 60
VERDICTS = {"ELIGIBLE", "RESEARCH_ONLY", "REJECTED", "UNKNOWN"}
STATUSES = {"idle", "working", "watching", "halted", "planned"}
EVENT_KINDS = {"observe", "admit", "reject", "entry", "exit", "alarm", "halt", "report"}
DESK_AGENTS = {"LEAD", "HOUND", "VAULT", "FLASH", "CASHOUT", "ALARM", "SHADOW", "ECHO", "CHIEF"}


def _txt(v, n):
    return v[:n] if isinstance(v, str) else ""


def _utc(s):
    """ISO-8601 UTC ('2026-12-16T14:05:07Z') -> unix seconds, or None."""
    if not isinstance(s, str) or not s.endswith("Z"):
        return None
    try:
        return datetime.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def _val(v):
    """A {value, as_of, source} reading, or None."""
    if not isinstance(v, dict) or _num(v.get("value")) is None:
        return None
    return dict(value=_num(v["value"]), as_of=_num(v.get("as_of")), source=_txt(v.get("source"), 30))


def clean_candles(rows, now):
    """Oldest first; a repeated time keeps the last row; rows more than a minute in the future are dropped."""
    seen = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, list) and len(r) >= 6:
            v = [_num(x) for x in r[:6]]
            if None not in v and v[0] > 0 and v[0] <= now + SNAP_FUTURE_S:
                seen[int(v[0])] = [int(v[0])] + v[1:]
    return [seen[k] for k in sorted(seen)][-400:]


def normalise_snapshot(d, now):
    """Check and tidy one snapshot. Raises ValueError when the header is unusable. Never invents values."""
    seq, gen = d.get("seq"), _utc(d.get("generated_utc"))
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0 or gen is None:
        raise ValueError("missing seq or generated_utc")
    src = d.get("source") if isinstance(d.get("source"), dict) else {}
    out = dict(seq=seq, generated=gen, source={k: _txt(src.get(k), 60) for k in ("desk", "db", "run_id", "exporter")},
               missing=[], skipped=0)
    toks = d.get("tokens")
    if isinstance(toks, list):
        out["tokens"], seen = [], set()
        for t in toks:
            mint = t.get("mint") if isinstance(t, dict) else None
            if not is_address(mint) or mint in seen:
                out["skipped"] += 1
                continue
            seen.add(mint)
            verdict = str(t.get("verdict", "")).upper()
            cands = t.get("candles") if isinstance(t.get("candles"), dict) else {}
            cs = {}
            for tf in ("1m", "5m"):
                c = cands.get(tf)
                if isinstance(c, dict):
                    rows = clean_candles(c.get("rows"), now)
                    if rows:
                        cs[tf] = dict(rows=rows, as_of=_num(c.get("as_of")), source=_txt(c.get("source"), 30))
            pool = t.get("pool")
            out["tokens"].append(dict(mint=mint, symbol=_txt(t.get("symbol"), 16) or "?", name=_txt(t.get("name"), 40),
                                      verdict=verdict if verdict in VERDICTS else "UNKNOWN", pool=pool if is_address(pool) else None,
                                      price_sol=_val(t.get("price_sol")), liq_sol=_val(t.get("liq_sol")),
                                      mcap_usd=_val(t.get("mcap_usd")), candles=cs))
    else:
        out["tokens"] = None
        out["missing"].append("tokens")
    ags = d.get("agents")
    if isinstance(ags, list):
        out["agents"] = {}
        for a in ags:
            if isinstance(a, dict) and a.get("name") in DESK_AGENTS:
                st = str(a.get("status", "")).lower()
                out["agents"][a["name"]] = dict(status=st if st in STATUSES else "unknown", last_event_t=_num(a.get("last_event_t")),
                                                detail=_txt(a.get("detail"), 120))
    else:
        out["agents"] = None
        out["missing"].append("agents")
    evs = d.get("events")
    if isinstance(evs, list):
        good = []
        for e in evs:
            if isinstance(e, dict) and _num(e.get("t")) is not None:
                k = str(e.get("kind", "")).lower()
                good.append(dict(id=_txt(str(e.get("id", "")), 40), t=_num(e["t"]), agent=_txt(e.get("agent"), 10) or "?",
                                 mint=e.get("mint") if is_address(e.get("mint")) else None,
                                 kind=k if k in EVENT_KINDS else "other", text=_txt(e.get("text"), 200)))
        out["events"] = sorted(good, key=lambda e: (e["t"], e["id"]))[-100:]
    else:
        out["events"] = None
        out["missing"].append("events")
    pos = d.get("positions")
    if isinstance(pos, dict):
        op, cl = [], []
        for p in pos.get("open") if isinstance(pos.get("open"), list) else []:
            if isinstance(p, dict) and is_address(p.get("mint")) and (_num(p.get("entry_price_sol")) or 0) > 0:
                op.append(dict(mint=p["mint"], entry_price_sol=_num(p["entry_price_sol"]), size_sol=_num(p.get("size_sol")),
                               opened_t=_num(p.get("opened_t")), next_tier_pct=_num(p.get("next_tier_pct")),
                               peak_price_sol=_num(p.get("peak_price_sol")), trail_armed=p.get("trail_armed") is True,
                               trail_pct=_num(p.get("trail_pct")) if 0 < (_num(p.get("trail_pct")) or 0) < 100 else None,
                               stop_price_sol=_num(p.get("stop_price_sol")) if (_num(p.get("stop_price_sol")) or 0) > 0 else None,
                               unrealized_pnl_sol=_num(p.get("unrealized_pnl_sol"))))
        for p in pos.get("closed_recent") if isinstance(pos.get("closed_recent"), list) else []:
            if isinstance(p, dict) and is_address(p.get("mint")) and (_num(p.get("entry_price_sol")) or 0) > 0:
                cl.append(dict(mint=p["mint"], entry_price_sol=_num(p["entry_price_sol"]), exit_price_sol=_num(p.get("exit_price_sol")),
                               size_sol=_num(p.get("size_sol")), opened_t=_num(p.get("opened_t")), closed_t=_num(p.get("closed_t")),
                               pnl_sol=_num(p.get("pnl_sol")), reason=_txt(p.get("reason"), 60)))
        out["positions"] = dict(as_of=_num(pos.get("as_of")), cash_sol=_num(pos.get("cash_sol")),
                                realized_pnl_sol=_num(pos.get("realized_pnl_sol")), open=op, closed_recent=cl)
    else:
        out["positions"] = None
        out["missing"].append("positions")
    h = d.get("halt")
    out["halt"] = dict(halted=h.get("halted") is True, reason=_txt(h.get("reason"), 120)) if isinstance(h, dict) else None
    return out


class Snapshot:
    """Reads the desk's snapshot file on request (read-only, size-capped). Keeps the last good one: a missing,
    unreadable or older file never replaces it, and the answer says how old the data is."""

    def __init__(self, path=None, clock=time.time):
        self.path, self.clock = path, clock
        self.good, self.note, self._lock = None, "", threading.Lock()

    def _serve(self, now, why=""):
        g = self.good
        age = max(0.0, now - g["generated"])
        return dict(ok=True, state="ok", age_s=round(age), stale=age > SNAP_STALE_S or bool(why), why=why, snapshot=g)

    def read(self):
        now = self.clock()
        if not self.path:
            return dict(ok=False, state="off")
        with self._lock:
            try:
                if os.path.getsize(self.path) > SNAP_MAX_BYTES:
                    raise ValueError("file too large")
                with open(self.path, "rb") as f:
                    d = json.loads(f.read(SNAP_MAX_BYTES + 1).decode("utf-8"))
            except FileNotFoundError:
                return self._serve(now, "the desk's file is gone; showing the last good one") if self.good else dict(ok=False, state="missing")
            except (OSError, ValueError, UnicodeDecodeError):
                return self._serve(now, "the desk's file couldn't be read; showing the last good one") if self.good else dict(ok=False, state="unreadable")
            if not isinstance(d, dict) or d.get("schema") != SNAP_SCHEMA:
                return dict(ok=False, state="unsupported", detail="not a Memecoin Desk snapshot")
            if d.get("version") != SNAP_VERSION:
                return dict(ok=False, state="unsupported", detail=f"format version {_txt(str(d.get('version')), 12)}")
            try:
                snap = normalise_snapshot(d, now)
            except ValueError:
                return self._serve(now, "the desk's file had no usable header; showing the last good one") if self.good else dict(ok=False, state="unreadable")
            g = self.good
            if g and (snap["seq"] < g["seq"] or snap["generated"] < g["generated"]):
                return self._serve(now, "an older desk file was ignored")
            self.good = snap
            return self._serve(now)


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
    if path == "/api/desk":
        if market.demo:
            return 200, dict(ok=False, demo=True)
        r = market.snap.read()
        if r.get("ok") and market.feed is not None:            # keep the desk's positions and tokens fresh in the feed
            snap = r["snapshot"]
            pools = {t["mint"]: t["pool"] for t in snap.get("tokens") or [] if t.get("pool")}
            for p in (snap.get("positions") or {}).get("open", []):
                if pools.get(p["mint"]):
                    market.feed.want(p["mint"], pools[p["mint"]], "sol", 1)
            for m, pool in list(pools.items())[:8]:
                market.feed.want(m, pool, "sol", 2)
        return 200, r
    if path.startswith("/api/dex/") or path == "/api/feed/health":
        return answer_dex(market.dex, market.demo, path, query, market.feed)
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


def start(port=PORT, demo=False, fetch=None, dex_fetch=None, snapshot=None, cache_dir=None, feed_loop=True):
    """Start the desk server on 127.0.0.1 in a background thread and return it (port 0 = any free port)."""
    feed = None if demo else desk_feed.Feed(fetch=dex_fetch, cache_dir=cache_dir)   # DEMO stays offline: no feed at all
    if feed is not None and feed_loop:
        feed.start()
    handler = type("DeskHandler", (Handler,), {"market": Market(fetch=fetch, demo=demo, dex=Dex(fetch=dex_fetch), feed=feed,
                                                                snap=Snapshot(snapshot))})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="desk").start()
    return srv


def main(argv=None):
    ap = argparse.ArgumentParser(description="Trading Desk: view-only charts and bot wheel")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--demo", action="store_true", help="made-up prices only, no internet")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    ap.add_argument("--snapshot", metavar="PATH", help="the Memecoin Desk's desk_snapshot.json (read only)")
    ap.add_argument("--cache-dir", metavar="DIR", help="keep candle history in DIR/desk_bars.sqlite (desk bars only)")
    a = ap.parse_args(argv)
    srv = start(a.port, demo=a.demo, snapshot=a.snapshot, cache_dir=a.cache_dir)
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
.wrap{max-width:1600px;margin:0 auto;padding:0 14px 64px}.wrap.det{padding-bottom:140px}
header{display:flex;align-items:center;gap:14px;height:52px;border-bottom:1px solid var(--line);margin:0 -14px 12px;padding:0 14px}
.brand{white-space:nowrap;display:flex;align-items:center;gap:8px;font-weight:650;font-size:15px;letter-spacing:-.2px}.brand small{font-weight:400;color:var(--dim);font-size:12px}
.status{display:flex;align-items:center;gap:6px;color:var(--dim);font-size:12px;white-space:nowrap;min-width:0;overflow:hidden}
.sdot{width:7px;height:7px;border-radius:50%;background:var(--up);flex:none}.sdot.amb{background:var(--amb)}.sdot.off{background:var(--mute)}
.demo{display:inline-block;font:600 10px var(--sans);letter-spacing:.6px;color:var(--amb);border:1px solid #5a4a22;border-radius:4px;padding:0 5px;line-height:16px;vertical-align:1px}
.bal{margin-left:auto;text-align:right;line-height:1.15;white-space:nowrap}.bal .k{font-size:11px;color:var(--dim)}.bal .v{font:600 18px var(--mono);font-variant-numeric:tabular-nums}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px;min-width:0}
.ph{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:600;color:var(--dim);margin-bottom:8px}.ph .r{margin-left:auto;font-weight:400}
.main{display:grid;grid-template-columns:220px minmax(0,1fr) 340px;grid-template-areas:"scout chart sig" "scout sub sig";align-items:start;gap:12px}
.scout{grid-area:scout}.scout .row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 8px;padding:6px 4px;border-bottom:1px solid #1F2833;cursor:pointer;border-radius:4px}
.scout .row:hover,.scout .row:focus-visible{background:#1F2833;outline:none}.scout .row.on{background:#1F2833}.scout .s{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.scout .s small{font:400 10px var(--mono);color:var(--mute);margin-left:4px}.scout .c{font:500 12px var(--mono);text-align:right}.scout .m{grid-column:1/3;font:11px var(--mono);color:var(--dim);display:flex;justify-content:space-between}
.scout .when{color:var(--mute)}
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
td{padding:5px 4px;border-bottom:1px solid #1F2833}#ent td{white-space:nowrap}td.n,th.n{text-align:right}
.empty{color:var(--mute);font-size:12px;padding:8px 0}
details.logbox summary{list-style:none;cursor:pointer}details.logbox summary::-webkit-details-marker{display:none}
@media (min-width:901px){details.logbox>summary{pointer-events:none}}
.strip{position:fixed;left:0;right:0;bottom:0;background:#0D1117f2;border-top:1px solid var(--line);z-index:5}
.strip .in{max-width:1600px;margin:0 auto;display:flex;overflow-x:auto;scrollbar-width:none;border-bottom:1px solid var(--line)}
.stat{max-width:1600px;margin:0 auto;display:flex;align-items:stretch;overflow-x:auto;scrollbar-width:none}
.stat .b{flex:1 0 auto;display:flex;align-items:center;gap:7px;padding:9px 14px;border-right:1px solid var(--line);white-space:nowrap;font-size:12px}
.stat .b .k{color:var(--dim)}.stat .b .v{font:500 12px var(--mono);font-variant-numeric:tabular-nums}
.dot{width:8px;height:8px;border-radius:50%;flex:none;background:var(--mute)}.dot.g{background:var(--up)}.dot.a{background:var(--amb)}.dot.r{background:var(--dn)}
.stat button{flex:none;margin-left:auto;position:sticky;right:0;background:#0D1117;background:transparent;color:var(--dim);border:0;border-left:1px solid var(--line);font:500 12px var(--sans);padding:0 14px;cursor:pointer}
.strip .none{padding:12px 14px;color:var(--mute);font-size:12px}
.cc{flex:1 0 0;min-width:240px;display:grid;grid-template-columns:minmax(0,1fr) auto 60px;grid-template-rows:auto auto;column-gap:8px;padding:6px 14px;border-right:1px solid var(--line);cursor:pointer}
.cc:last-child{border-right:0}.cc.on{background:#151B23;box-shadow:inset 0 2px 0 var(--txt)}
.cc .sym{font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.cc .sym small{font:400 10px var(--mono);color:var(--mute);margin-left:4px}
.cc .c{font:500 12px var(--mono);text-align:right;font-variant-numeric:tabular-nums}
.cc .spk{grid-column:3;grid-row:1/3;width:60px;height:26px;align-self:center}
.cc .m{grid-column:1/3;display:flex;gap:10px;font:11px var(--mono);color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden}
.note{font-size:11px;color:var(--mute);margin-top:10px}.note a{color:var(--dim)}
.find{display:flex;gap:6px;align-items:center;margin-top:8px;flex-wrap:wrap}.find input{flex:1 1 260px;min-width:0;background:#0D1117;color:var(--txt);border:1px solid var(--line);border-radius:6px;font:12px var(--mono);padding:5px 8px}
.find button{background:#1F2833;color:var(--txt);border:1px solid #3A4656;border-radius:6px;font:500 12px var(--sans);padding:4px 10px;cursor:pointer}.find .msg{font-size:12px;color:var(--dim)}
.live{font:600 10px var(--sans);letter-spacing:.6px;color:var(--up)}.dsk{font:600 10px var(--sans);letter-spacing:.6px;color:#6EA8FE}
@media (max-width:900px){.wrap{padding:0 10px 70px}header{margin:0 -10px 10px;padding:0 10px;gap:8px}
 .main,.sub2{grid-template-columns:1fr}.main{grid-template-areas:"chart" "scout" "sig" "sub"}.stat .b{padding:8px 10px}.stat .b .k{display:none}.cwrap{height:300px}.chartHead .px{font-size:20px}.tabs.r{margin-left:0}
 .bal .v{font-size:15px}.status .src{display:none}.brand small{display:none}#wheel{height:170px}.cc{flex:0 0 78%;scroll-snap-align:start}.strip .in{scroll-snap-type:x mandatory}.log{max-height:none}}
</style></head><body><div class="wrap">
<header>
 <div class="brand"><svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true"><line x1="7" y1="2" x2="7" y2="20" stroke="#3DDC97" stroke-width="1.5"/><rect x="4" y="6" width="6" height="9" rx="1" fill="#3DDC97"/><line x1="15" y1="4" x2="15" y2="19" stroke="#FF6B6B" stroke-width="1.5"/><rect x="12" y="8" width="6" height="7" rx="1" fill="#FF6B6B"/></svg>Trading Desk <small>Memecoin Desk</small></div>
 <div class="status" title="Market Mode is a BTC/SOL regime reading, not an agent"><span class="sdot off" id="sdot"></span><span id="srcTxt">Market Mode: connecting…</span></div>
 <div class="bal"><div class="k" id="balK">Paper P&amp;L</div><div class="v" id="bal">–</div></div>
</header>

<div class="main">
 <div class="panel scout"><div class="ph">Scouted <span class="r" id="scoutSum">last 15 min</span></div><div id="scout"><div class="empty">Waiting for data…</div></div></div>
 <div class="panel chartP">
  <div class="chartHead"><span class="pair" id="pair">No token</span><span class="mint" id="mint"></span><span class="px" id="cpx"></span><span class="num" id="cchg"></span><span class="srcl dim" id="csrc"></span>
   <div class="tabs" id="ttabs"></div><div class="tabs r" id="tfs"></div></div>
  <form class="find" id="find" hidden autocomplete="off"><input id="findIn" aria-label="Solana token or pool address" placeholder="Paste a Solana token or pool address" spellcheck="false"><button type="submit">Show chart</button><span class="msg" id="findMsg" role="status"></span></form>
  <div class="cwrap"><canvas id="chart"></canvas><div id="marks"></div><div id="tip" role="tooltip"></div>
   <div class="wait" id="wait"><b id="waitT">Waiting for Memecoin Desk data</b><span id="waitS">Charts appear when Grok's Memecoin Desk shares the tokens it tracks.</span><span class="mute">Nothing is simulated in this view. Open the <a href="?demo=1" style="color:var(--dim)">DEMO view</a> to preview with made-up tokens.</span></div></div>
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
   <div style="overflow-x:auto"><table><thead><tr><th>Time</th><th>Token</th><th class="n">Entry</th><th class="n">Move</th><th>Exit plan</th><th class="n">Result</th></tr></thead><tbody id="ent"></tbody></table></div></div>
 </div>
</div>
<div class="note" id="note">View only. The Memecoin Desk (Grok's LEAD and its 8 bots) has not shared data with this page yet, so nothing below is simulated. Market Mode at the top is BTC and SOL from Coinbase's public prices.</div>
</div>
<div class="strip"><div class="in" id="strip" hidden></div><div class="stat" id="stat"><div id="statB" role="status" aria-label="Desk status" style="display:flex;flex:1 0 auto"></div><button type="button" id="detBtn" aria-expanded="false" aria-controls="strip" onclick="toggleDet()">Details</button></div></div>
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
const S={kinds:{},deskRes:null,deskTokens:[],stripKey:"",liveAt:0,liveStale:false,liveErr:"",chartErr:{},candAt:{},demo:false,tokens:[],sel:null,tf:"1m",candles:{},mm:{},mmSrc:{},log:[],open:[],closed:[],admit:0,reject:0,markers:[],hover:null};
const fmt=(v,d)=>{if(v==null||isNaN(v))return"–";return v.toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d})};
const fp=v=>{if(v==null||isNaN(v))return"–";if(v>=1)return fmt(v,2);const z=Math.max(0,-Math.floor(Math.log10(v))-1);return v.toFixed(Math.min(z+4,12))};   // tiny memecoin prices
const usdK=v=>v>=1e6?"$"+(v/1e6).toFixed(2)+"M":v>=1e3?"$"+(v/1e3).toFixed(1)+"K":"$"+fmt(v,0);
const sol=v=>(v>=0?"+":"−")+Math.abs(v).toFixed(4)+" SOL";const pct=v=>(v>=0?"+":"−")+Math.abs(v).toFixed(1)+"%";
const hhmm=t=>new Date(t).toTimeString().slice(0,5),hms=t=>new Date(t).toTimeString().slice(0,8);
const shortMint=m=>m.slice(0,4)+"…"+m.slice(-4);
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));   // names come from outside APIs
function fit(c){const r=c.getBoundingClientRect(),d=window.devicePixelRatio||1;if(c.width!==Math.round(r.width*d)||c.height!==Math.round(r.height*d)){c.width=Math.round(r.width*d);c.height=Math.round(r.height*d)}const x=c.getContext("2d");x.setTransform(d,0,0,d,0,0);return[x,r.width,r.height]}
const NET=[];function netMark(ok){const now=Date.now();NET.push([now,ok]);while(NET.length&&now-NET[0][0]>60000)NET.shift();S.netOk=NET.filter(x=>x[1]).length;S.netFail=NET.length-S.netOk}
async function j(u){let d;try{const r=await fetch(u,{cache:"no-store"});d=await r.json()}catch(e){netMark(false);throw e}netMark(d.ok!==false||d.demo===true||d.state==="missing"||d.state==="off");return d}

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
  null;if(!demo)$("note").innerHTML="Live market charts: Solana pools trending on GeckoTerminal (1m/5m candle history), with DexScreener's live price moving the newest candle. Prices are in USD. These are market prices only: the Memecoin Desk (Grok's LEAD and its 8 bots) has not shared its tokens, decisions or paper trades with this page yet, so the desk panels stay empty and nothing is simulated. Market Mode at the top is BTC and SOL from Coinbase's public prices. Data: <a href=\"https://www.geckoterminal.com\" target=\"_blank\" rel=\"noopener\">GeckoTerminal</a>, <a href=\"https://dexscreener.com\" target=\"_blank\" rel=\"noopener\">DexScreener</a>.";
 const idx=stepIndex();
 $("steps").innerHTML=STEPS.map((s,i)=>{let cls=s.built?"":"plan";if(run&&s.built){if(run.done||idx>i)cls=(i===3&&!run.vault.ok)?"no":(i===7&&!run.vault.ok)?"":"ok";else if(idx===i)cls="on"}
  if(run&&!s.built&&idx===i&&!run.done)cls="plan on";
  return`<div class="row ${cls}"><span class="d"></span><span>${i+1}. ${s.n}</span><span class="t">${s.built?s.a:"planned"}</span></div>`}).join("");
 if(!demo&&S.deskRes&&S.deskRes.ok)return renderDesk();
 if(!demo){deskWait();$("sOpen").textContent="–";$("sAR").textContent="–";$("bal").textContent="–";$("balK").textContent="Paper P&L";$("bal").title="No Memecoin Desk data yet";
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
 const dk=!S.demo&&S.deskRes&&S.deskRes.ok?S.deskRes.snapshot:null,ag=dk&&dk.agents||{},busy=n=>ag[n]&&/working|watching/.test(ag[n].status);
 BOTS.forEach(b=>{const a=-Math.PI/2+b.i/8*Math.PI*2,px=cx+Math.cos(a)*R,py=cy+Math.sin(a)*R,on=actv===b.n||busy(b.n),off=b.state!=="built",hl=ag[b.n]&&ag[b.n].status==="halted";
  if(on){x.strokeStyle=b.c;x.globalAlpha=.7;x.beginPath();x.moveTo(px,py);x.lineTo(cx,cy);x.stroke();x.globalAlpha=1}
  x.globalAlpha=off?.45:1;x.fillStyle=on?b.c:"#151B23";x.strokeStyle=hl?"#FF6B6B":b.c;x.lineWidth=1.5;if(off)x.setLineDash([2,2]);x.beginPath();x.arc(px,py,on?8:6,0,7);x.fill();x.stroke();x.setLineDash([]);
  x.fillStyle=on?"#E6EDF3":"#8B98A9";x.font=`${on?600:400} 10px system-ui,sans-serif`;const side=px<cx-4?-1:px>cx+4?1:0;x.textAlign=side<0?"right":side>0?"left":"center";x.textBaseline="middle";
  x.fillText(b.n,px+side*12,py+(side?0:(py<cy?-14:14)));x.globalAlpha=1});
 const leadOn=actv==="LEAD"||busy("LEAD");x.fillStyle=leadOn?"#1F2833":"#0D1117";x.strokeStyle=leadOn?"#F2B84B":"#3A4656";x.lineWidth=1.5;x.beginPath();x.arc(cx,cy,R*.36,0,7);x.fill();x.stroke();
 x.fillStyle="#E6EDF3";x.font="600 12px system-ui,sans-serif";x.textAlign="center";x.textBaseline="middle";x.fillText("LEAD",cx,cy-8);
 x.font="10px system-ui,sans-serif";
 if(!S.demo){if(dk&&dk.halt&&dk.halt.halted){x.fillStyle="#FF6B6B";x.fillText("HALTED",cx,cy+8)}else if(dk){x.fillStyle=S.deskRes.stale?"#F2B84B":"#3DDC97";x.fillText(S.deskRes.stale?"desk data stale":"desk live",cx,cy+8)}
  else{x.fillStyle="#5C6878";x.fillText("waiting for data",cx,cy+8)}return}
 const lab=!run?"":run.done?$("verdict").textContent:cur?(cur.built?cur.n.toLowerCase():"planned step"):"";
 const tag=$("verdict").textContent;x.fillStyle=!run||!run.done?"#F2B84B":tag==="ENTER"||tag==="ADMIT"?"#3DDC97":tag==="REJECT"?"#FF6B6B":"#8B98A9";x.fillText(run?`${run.t.sym}`:"",cx,cy+6);x.fillText(lab,cx,cy+19)}

// ---------- chart
function ema(a,n){const k=2/(n+1);let e=a[0];return a.map(v=>e=v*k+e*(1-k))}
function drawChart(){const cv=$("chart"),t=S.tokens.find(x=>x.mint===S.sel),cs=t&&S.candles[t.mint+"|"+S.tf];$("wait").hidden=!!cs;$("legend").hidden=!cs;
 const[x,W,H]=fit(cv);x.clearRect(0,0,W,H);if(!cs){placeMarks([]);if(!S.demo){$("waitT").textContent=!t?(S.liveErr||"Loading trending Solana pools…"):(S.chartErr[t.mint+"|"+S.tf]||"Loading live chart…");
  $("waitS").textContent="Live market data from GeckoTerminal and DexScreener. The Memecoin Desk's own trades aren't wired in yet."}
  $("pair").textContent=t?t.sym:"No token";$("mint").textContent="";$("cpx").textContent="";$("cchg").textContent="";$("csrc").textContent="";return}
 x.font="11px ui-monospace,monospace";const pw=Math.max(...cs.flatMap(r=>[x.measureText(fp(r[2])).width,x.measureText(fp(r[3])).width]));
 const pad=Math.ceil(pw)+14,n=Math.min(cs.length,Math.max(40,Math.floor((W-pad)/(W<500?5:7)))),d=cs.slice(-n),ch=H*.8,vh=H*.13;
 const cl=cs.map(r=>r[4]),e9=ema(cl,9).slice(-n),e21=ema(cl,21).slice(-n),o=S.open.find(p=>p.mint===t.mint);
 const trl=o=>o.trail??TRAIL,lv=o?[o.entry,...TIERS.slice(o.tier).map(p=>o.entry*(1+p/100)).slice(0,1),...(o.armed?[o.peak*(1-trl(o)/100)]:[]),...(o.stop?[o.stop]:[])]:[];
 let hi=Math.max(...d.map(r=>r[2]),...lv),lo=Math.min(...d.map(r=>r[3]),...lv);const m=(hi-lo)*.06||hi*.01;hi+=m;lo-=m;
 const Y=v=>6+(hi-v)/(hi-lo)*(ch-6),bw=(W-pad)/n,X=i=>i*bw+bw/2,vmax=Math.max(...d.map(r=>r[5]))||1;
 x.textBaseline="middle";x.textAlign="left";
 for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4,y=Y(v);x.strokeStyle="#1F2833";x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(W-pad,y);x.stroke();x.fillStyle="#5C6878";x.fillText(fp(v),W-pad+6,y)}
 const kd=(S.kinds[t.mint+"|"+S.tf]||[]).slice(-n),tsec=(d.length>1?d[d.length-1][0]-d[d.length-2][0]:60)||60,gsec={"1m":60,"5m":300,"15m":900}[S.tf]||tsec;
 d.forEach((r,i)=>{if(i&&r[0]-d[i-1][0]>gsec){x.save();x.strokeStyle="#F2B84B55";x.setLineDash([2,3]);x.beginPath();x.moveTo(X(i)-bw/2,6);x.lineTo(X(i)-bw/2,ch);x.stroke();x.restore()}   // unknown gap
  const soft=kd[i]==="sampled"||kd[i]==="provisional";x.globalAlpha=soft?.45:1;
  const col=kd[i]==="no_trade"?"#5C6878":r[4]>=r[1]?"#3DDC97":"#FF6B6B";x.strokeStyle=col;x.fillStyle=col;x.beginPath();x.moveTo(X(i),Y(r[2]));x.lineTo(X(i),Y(r[3]));x.stroke();
  const y1=Y(Math.max(r[1],r[4])),y2=Y(Math.min(r[1],r[4]));x.fillRect(X(i)-bw*.33,y1,Math.max(1,bw*.66),Math.max(1,y2-y1));
  x.globalAlpha=.35;const h=r[5]/vmax*vh;x.fillRect(X(i)-bw*.33,H-h-16,Math.max(1,bw*.66),h);x.globalAlpha=1});
 [[e9,"#F2B84B"],[e21,"#8FA3FF"]].forEach(([e,c])=>{x.strokeStyle=c;x.lineWidth=1.2;x.beginPath();e.forEach((v,i)=>i?x.lineTo(X(i),Y(v)):x.moveTo(X(i),Y(v)));x.stroke()});x.lineWidth=1;
 const lines=[];if(o){lines.push({y:Y(o.entry),price:o.entry,kind:"paper entry",who:"FLASH",c:"#E6EDF3",dash:[4,4]});
  TIERS.forEach((p,i)=>{if(i>=o.tier){const v=o.entry*(1+p/100);if(v<=hi&&v>=lo)lines.push({y:Y(v),price:v,kind:`take-profit +${p}%`,who:"CASHOUT",c:"#3DDC97",dash:[1,3]})}});
  if(o.armed){const v=o.peak*(1-trl(o)/100);lines.push({y:Y(v),price:v,kind:`trailing exit ${trl(o)}%`,who:"CASHOUT",c:"#F2B84B",dash:[4,4]})}
  if(o.stop){lines.push({y:Y(o.stop),price:o.stop,kind:Math.abs(o.stop/o.entry-1)<0.002?"break-even stop":"stop",who:"CASHOUT",c:"#FF6B6B",dash:[2,2]})}}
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
 $("pair").textContent=t.sym;$("mint").textContent=t.mint;$("mint").title=S.demo?"Solana token address (made up in DEMO)":"Solana token address"+(t.pool?" · pool "+t.pool:"");$("cpx").textContent=(S.demo||unitOf(t)==="SOL"?"":"$")+fp(last)+(unitOf(t)==="SOL"&&!S.demo?" SOL":"");
 const chg=change1h(t);const cg=$("cchg");cg.textContent=pct(chg)+" 1h";cg.className="num "+(chg>=0?"up":"dn");
 if(S.demo){$("csrc").innerHTML='<span class="demo">DEMO</span> synthetic prices';return}
 const ca=S.candAt[t.mint+"|"+S.tf]||{},lst=!S.liveAt||Date.now()-S.liveAt>LIVE_STALE||S.liveStale,old=t.priceAt&&Date.now()-t.priceAt>FIELD_OLD_MS;
 const tag=t.desk?'<span class="dsk">DESK</span> ':'<span class="live">LIVE</span> ',cand=ca.src==="desk"?`desk ${S.tf} candles`:`GeckoTerminal ${S.tf==="1m"?"1m":S.tf+" (rolled from 1m)"} candles${ca.stale?' <span class="amb">(stale)</span>':""}${ca.gaps?` · <span class="amb">${ca.gaps} gap${ca.gaps>1?"s":""}</span>`:""}${ca.vUnit?" · vol "+esc(ca.vUnit):""}`;
 const price=t.pool?" · DexScreener price "+(S.liveAt?`<span class="${lst?"amb":""}">${hms(S.liveAt)}${lst?" stale":""}</span>`:'<span class="amb">waiting</span>'):"";
 $("csrc").innerHTML=tag+cand+price+(old?` · <span class="mute">price as of ${hhmm(t.priceAt)}</span>`:"")+" · "+unitOf(t)}
function placeMarks(gs){const box=$("marks"),keep=new Set();S.markers=gs;
 for(const g of gs){const key=g.items.map(l=>l.kind).join("|");keep.add(key);let b=[...box.children].find(e=>e.dataset.key===key);
  if(!b){b=document.createElement("button");b.className="mk";b.dataset.key=key;b.type="button";
   ["focus","mouseenter","click"].forEach(ev=>b.addEventListener(ev,()=>showTip(b)));["blur","mouseleave"].forEach(ev=>b.addEventListener(ev,()=>{if(document.activeElement!==b)hideTip()}));box.appendChild(b)}
  const one=g.items.length===1,l0=g.items[0];b.textContent=one?l0.kind:`${g.items.length} lines`;b.style.top=(g.y-9)+"px";b.style.borderColor=one?l0.c:"#8B98A9";b.style.color=one?l0.c:"#E6EDF3";b._items=g.items;
  b.setAttribute("aria-label",(one?"":g.items.length+" lines: ")+g.items.map(l=>`${l.who} ${l.kind} ${fp(l.price)}`).join(", ")+(S.demo?" (demo)":" (desk)"))}
 for(const e of [...box.children])if(!keep.has(e.dataset.key))box.removeChild(e);
 const open=document.activeElement&&document.activeElement.parentNode===box?document.activeElement:null;if(open)showTip(open);else if(!gs.length)hideTip()}
function showTip(b){const tip=$("tip"),wrap=b.parentNode.parentNode;
 tip.innerHTML=b._items.map(l=>`<div><span style="color:${l.c}">${l.who}</span> ${l.kind} <b>${fp(l.price)}</b></div>`).join("")+`<div class="dim" style="font-size:10px;margin-top:2px">${S.demo?"DEMO":"Memecoin Desk"}</div>`;
 tip.style.display="block";const top=b.offsetTop,maxTop=wrap.clientHeight-tip.offsetHeight-4;tip.style.left=(b.offsetLeft+b.offsetWidth+6)+"px";tip.style.top=Math.max(4,Math.min(top,maxTop))+"px"}
function hideTip(){$("tip").style.display="none"}
$("chart").addEventListener("mousemove",e=>{S.hover={x:e.offsetX};drawChart()});$("chart").addEventListener("mouseleave",()=>{S.hover=null;drawChart()});

// ---------- token strip and tabs
function spark(c,data,col){const[x,W,H]=fit(c);x.clearRect(0,0,W,H);if(!data||data.length<2)return;const hi=Math.max(...data),lo=Math.min(...data),r=hi-lo||1;
 x.strokeStyle=col;x.lineWidth=1.3;x.beginPath();data.forEach((v,i)=>{const px=i/(data.length-1)*W,py=2+(hi-v)/r*(H-4);i?x.lineTo(px,py):x.moveTo(px,py)});x.stroke()}
function buildStrip(){if(!S.tokens.length){$("strip").innerHTML=`<div class="none">${S.demo?"No tracked memecoins yet: waiting for Memecoin Desk data.":esc(S.liveErr||"Loading trending Solana pools…")}</div>`;$("ttabs").innerHTML="";$("tfs").innerHTML="";return}
 $("strip").innerHTML=S.tokens.map(t=>`<div class="cc" id="cc_${t.mint}" tabindex="0" onclick="pick('${t.mint}')" onkeydown="if(event.key==='Enter')pick('${t.mint}')" title="${esc(t.name)} · ${t.mint}${S.demo?" (made up)":" · pool "+t.pool}"><span class="sym">${esc(t.sym)}<small>${shortMint(t.mint)}</small>${S.demo?"":t.desk?' <span class="dsk">DESK</span>':' <span class="live">LIVE</span>'}</span><span class="c" id="ch_${t.mint}"></span><canvas class="spk" id="sp_${t.mint}"></canvas>
 <div class="m"><span id="px_${t.mint}"></span><span id="mc_${t.mint}"></span><span id="lq_${t.mint}"></span>${S.demo?'<span class="amb">DEMO</span>':""}</div></div>`).join("");
 $("ttabs").innerHTML=S.tokens.map(t=>`<button id="tt_${t.mint}" onclick="pick('${t.mint}')" title="${t.mint}">${esc(t.sym)}${S.tokens.filter(x=>x.sym===t.sym).length>1?" · "+t.mint.slice(0,4):""}</button>`).join("");
 $("tfs").innerHTML=(S.demo?["1m","5m"]:["1m","5m","15m"]).map(f=>`<button id="tf_${f}" onclick="pickTf('${f}')">${f}</button>`).join("")}
// 1h move: one rule for the chart and the strip, whatever timeframe is shown. Reference = the close of the
// last candle that started at least 3600 s before the newest candle (1m series first, 5m if no 1m).
function closeAt(cs,ts){let r=cs[0];for(const c of cs){if(c[0]<=ts)r=c;else break}return r[4]}
function change1h(t){const cs=S.candles[t.mint+"|1m"]||S.candles[t.mint+"|5m"];if(!cs||!cs.length||t.price==null)return t.chg1h??0;return(t.price/closeAt(cs,cs[cs.length-1][0]-3600)-1)*100}
function drawStrip(){for(const t of S.tokens){const cs=S.candles[t.mint+"|1m"],ch=change1h(t);$("cc_"+t.mint).className="cc"+(t.mint===S.sel?" on":"");
 const c=$("ch_"+t.mint);c.textContent=pct(ch)+" 1h";c.className="c "+(ch>=0?"up":"dn");const px=$("px_"+t.mint),old=!S.demo&&t.priceAt&&Date.now()-t.priceAt>FIELD_OLD_MS;px.textContent=(S.demo||unitOf(t)==="SOL"?"":"$")+fp(t.price);px.className=old?"mute":"";px.title=(unitOf(t)==="SOL"&&!S.demo?"price in SOL":"")+(old?" · as of "+hhmm(t.priceAt):"");$("mc_"+t.mint).textContent="mcap "+(t.mcap==null?"–":usdK(t.mcap));$("lq_"+t.mint).textContent=S.demo||t.desk?"liq "+(t.liq==null?"–":fmt(t.liq,1))+" SOL":"liq "+(t.liqUsd==null?"–":usdK(t.liqUsd));
 spark($("sp_"+t.mint),(cs||[]).slice(-60).map(r=>r[4]),ch>=0?"#3DDC97":"#FF6B6B")}
 S.tokens.forEach(t=>$("tt_"+t.mint).className=t.mint===S.sel?"on":"");["1m","5m","15m"].forEach(f=>$("tf_"+f)&&($("tf_"+f).className=f===S.tf?"on":""))}
function pick(m){S.sel=m;drawStrip();drawChart();drawScout();if(!S.demo)loadCandles()}function pickTf(f){S.tf=f;drawStrip();drawChart();if(!S.demo)loadCandles()}

// ---------- live market (normal view only): GeckoTerminal candle history + DexScreener live price, via this server
const LIVE_MS=5000,LIVE_STALE=30000,B58=/^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
function liveTok(p,pinned){return{sym:p.symbol,name:p.name,mint:p.mint,pool:p.pool,price:p.price_usd,mcap:p.mcap_usd??p.fdv_usd,liqUsd:p.liq_usd,chg1h:p.chg_h1,chg24:p.chg_h24,pinned:!!pinned}}
async function loadTrending(){let d;try{d=await j("/api/dex/trending")}catch(e){d={ok:false,error:"offline"}}
 if(!d.ok){S.liveErr=d.error==="busy"?"Free data limit reached, retrying shortly…":"Trending pools unavailable right now, retrying…";if(!S.tokens.length){buildStrip();drawChart()}return}
 S.liveErr="";const keep=S.tokens.filter(t=>t.pinned||t.desk),seen=new Set(keep.map(t=>t.mint)),add=[];
 for(const p of d.pools)if(!seen.has(p.mint)&&B58.test(p.mint)&&B58.test(p.pool)){seen.add(p.mint);add.push(liveTok(p))}
 const old=Object.fromEntries(S.tokens.map(t=>[t.mint,t]));S.tokens=[...keep,...add].slice(0,12).map(t=>old[t.mint]&&!t.pinned&&!t.desk?Object.assign(old[t.mint],{chg1h:t.chg1h??old[t.mint].chg1h}):t);
 if(!S.tokens.find(t=>t.mint===S.sel))S.sel=S.tokens.length?S.tokens[0].mint:null;buildStrip();drawStrip();drawChart();loadCandles();loadLive()}
async function loadCandles(){const t=S.tokens.find(x=>x.mint===S.sel);if(!t)return;const tf=S.tf,k=t.mint+"|"+tf;let d;
 if((S.candAt[k]||{}).src==="desk")return;                  // the desk's own candles win
 if(!t.pool){if(!S.candles[k])S.chartErr[k]="No candles for this token";drawChart();return}
 try{d=await j(`/api/dex/candles?pool=${t.pool}&mint=${t.mint}&tf=${tf}&unit=${unitOf(t)==="SOL"?"sol":"usd"}`)}catch(e){d={ok:false,error:"offline"}}
 if((S.candAt[k]||{}).src==="desk")return;
 if(d.ok&&d.candles.length){const cs=d.candles.map(r=>r.slice()),kd=(d.kinds||cs.map(()=>"trade")).slice(),sm=d.sampled;
  if(sm&&sm.t>cs[cs.length-1][0]){cs.push([sm.t,sm.o,sm.h,sm.l,sm.c,0]);kd.push("sampled")}    // live samples: an overlay, never a real bar
  S.candles[k]=cs;S.kinds[k]=kd;S.candAt[k]={at:d.as_of*1000,stale:d.stale,vUnit:d.v_unit,gaps:(d.gaps||[]).length,lag:d.lag_s,src:"feed"};delete S.chartErr[k];applyLive(t)}
 else if(!S.candles[k])S.chartErr[k]=d.ok?(d.state==="loading"?"Loading candle history…":"No candle history for this pool yet"):d.error==="busy"?"Free data limit reached, retrying shortly…":"Chart history unavailable right now, retrying…";
 drawChart();drawStrip()}
async function loadLive(){const ps=S.tokens.map(t=>t.pool).filter(Boolean);if(!ps.length)return;let d;
 try{d=await j("/api/dex/live?pools="+ps.join(","))}catch(e){d={ok:false}}
 if(!d.ok){S.liveStale=true;drawChart();return}const at=d.as_of*1000;if(at<S.liveAt)return;   // an older answer arriving late is ignored
 S.liveAt=at;S.liveStale=!!d.stale;
 for(const t of S.tokens){const x=d.live[t.pool];if(!x)continue;const v=unitOf(t)==="SOL"?x.price_sol:x.price_usd;if(v==null)continue;t.price=v;t.priceAt=at;t.mcap=x.mcap_usd??x.fdv_usd??t.mcap;t.liqUsd=x.liq_usd??t.liqUsd;t.chg1h=x.chg_h1??t.chg1h;t.chg24=x.chg_h24??t.chg24;applyLive(t)}
 drawStrip();drawChart()}
// The live price moves the newest candle, or opens the next one when its time bucket starts. Older prices never rewrite history.
// A live price only moves the "sampled" overlay bar for the open interval; it never creates or rewrites a real bar.
function applyLive(t){if(t.price==null||!S.liveAt)return;const ts=Math.floor(S.liveAt/1000);
 for(const f of ["1m","5m","15m"]){const k=t.mint+"|"+f,cs=S.candles[k],kd=S.kinds[k];if(!cs||!cs.length||!kd)continue;const sec={"1m":60,"5m":300,"15m":900}[f],b=Math.floor(ts/sec)*sec,l=cs[cs.length-1],p=t.price;
  if(kd[kd.length-1]==="sampled"&&b===l[0]){l[2]=Math.max(l[2],p);l[3]=Math.min(l[3],p);l[4]=p}
  else if(b>l[0]&&kd[kd.length-1]!=="sampled"){cs.push([b,p,p,p,p,0]);kd.push("sampled")}}}
async function findAddr(e){e.preventDefault();const a=$("findIn").value.trim(),m=$("findMsg");
 if(!B58.test(a)){m.textContent="That isn't a Solana address.";return}m.textContent="Looking up…";let d;
 try{d=await j("/api/dex/find?address="+encodeURIComponent(a))}catch(x){d={ok:false}}
 if(!d.ok){m.textContent=d.error==="busy"?"Free data limit reached, try again in a minute.":"No Solana pool found for that address.";return}
 S.tokens=[liveTok(d,true),...S.tokens.filter(t=>t.mint!==d.mint)].slice(0,10);S.sel=d.mint;m.textContent=`Showing ${d.symbol}${d.dex?" ("+d.dex+", most liquid pool)":""}`;
 buildStrip();drawStrip();drawChart();loadCandles();loadLive()}
// ---------- the Memecoin Desk's own data: the desk writes desk_snapshot.json, this server reads it at /api/desk
const FIELD_OLD_MS=1800000,TAGOF={admit:"ADMIT",reject:"REJECT",entry:"ENTER",exit:"EXIT",observe:"FOUND",alarm:"ALARM",halt:"HALT",report:"NOTE",other:"NOTE"};
const unitOf=t=>t&&t.desk?"SOL":"USD";
async function loadDesk(){let d;try{d=await j("/api/desk")}catch(e){d={ok:false,state:"offline"}}S.deskRes=d;
 if(d.ok)applyDesk(d.snapshot);else if(S.tokens.some(t=>t.desk)){S.tokens=S.tokens.filter(t=>!t.desk||t.pinned);S.tokens.forEach(t=>t.desk=false);S.open=[];S.closed=[];arrange()}
 render();drawChart();if(S.sel&&!S.candles[S.sel+"|"+S.tf]&&!S.chartErr[S.sel+"|"+S.tf])loadCandles()}
function applyDesk(s){const now=Date.now(),old=Object.fromEntries(S.tokens.map(t=>[t.mint,t])),desk=[];
 for(const x of s.tokens||[]){const t=old[x.mint]&&old[x.mint].desk?old[x.mint]:{mint:x.mint,desk:true};
  const pa=x.price_sol&&x.price_sol.as_of?x.price_sol.as_of*1000:0;
  Object.assign(t,{sym:x.symbol,name:x.name,pool:x.pool||t.pool||null,verdict:x.verdict,liq:x.liq_sol?x.liq_sol.value:null,mcap:x.mcap_usd?x.mcap_usd.value:t.mcap??null,desk:true});
  if(x.price_sol&&(!t.priceAt||pa>t.priceAt)){t.price=x.price_sol.value;t.priceAt=pa||now}
  for(const f of ["1m","5m"]){const c=x.candles[f];if(c){const k=x.mint+"|"+f;S.candles[k]=c.rows.map(r=>r.slice());S.candAt[k]={at:(c.as_of||0)*1000,src:"desk"};delete S.chartErr[k]}}
  desk.push(t)}
 S.deskTokens=desk;const sym=m=>(desk.find(t=>t.mint===m)||{}).sym||shortMint(m),pos=s.positions;
 S.open=pos?pos.open.map(o=>({mint:o.mint,sym:sym(o.mint),entry:o.entry_price_sol,size:o.size_sol,t:(o.opened_t||0)*1000,
   tier:o.next_tier_pct==null?TIERS.length:Math.max(0,TIERS.indexOf(o.next_tier_pct)),peak:o.peak_price_sol??o.entry_price_sol,armed:o.trail_armed,trail:o.trail_pct??TRAIL,stop:o.stop_price_sol,unreal:o.unrealized_pnl_sol})):[];
 S.closed=pos?pos.closed_recent.map(o=>({mint:o.mint,sym:sym(o.mint),entry:o.entry_price_sol,exit:o.exit_price_sol,size:o.size_sol,t:(o.opened_t||0)*1000,exitT:(o.closed_t||0)*1000,pnl:o.pnl_sol,why:o.reason})):[];
 arrange()}
// Desk tokens first, then pasted ones, then trending pools; the strip is rebuilt only when the list of tokens changes.
function arrange(){const d=S.tokens.filter(t=>t.desk),p=S.tokens.filter(t=>!t.desk&&t.pinned),r=S.tokens.filter(t=>!t.desk&&!t.pinned),dm=new Set((S.deskTokens||[]).map(t=>t.mint));
 const list=[...(S.deskRes&&S.deskRes.ok?S.deskTokens:d),...p.filter(t=>!dm.has(t.mint)),...r.filter(t=>!dm.has(t.mint))].slice(0,12),key=list.map(t=>t.mint+(t.desk?"d":"")).join();
 S.tokens=list;if(!S.tokens.find(t=>t.mint===S.sel))S.sel=S.tokens.length?S.tokens[0].mint:null;
 if(key!==S.stripKey){S.stripKey=key;buildStrip()}drawStrip()}
function deskWait(){const r=S.deskRes||{},m=r.state==="unsupported"?`This screen can't read the desk's data (${r.detail||"unknown format"}). Nothing from it is shown.`:
  r.state==="unreadable"?"The desk's data file couldn't be read yet.":"No Memecoin Desk activity yet.";
 $("vWhy").textContent=m;$("verdict").className="vtag WAITING";$("verdict").textContent="WAITING";$("vWho").textContent="";$("vCoin").textContent=r.state==="unsupported"?"format not supported":"";
 return m}
function renderDesk(){const r=S.deskRes,s=r.snapshot,pos=s.positions,ev=s.events,np='<span class="mute">not provided by the desk</span>';
 const age=r.age_s<90?r.age_s+"s":Math.round(r.age_s/60)+" min";
 $("vCoin").innerHTML=`<span class="dsk">DESK</span> ${age} ago`+(r.stale?' <span class="amb">stale</span>':"")+(s.skipped?` · ${s.skipped} skipped (bad address)`:"");$("vCoin").title=r.why||"";
 $("sOpen").innerHTML=pos?`${pos.open.length} / ${MAX_OPEN}`:np;$("sAR").innerHTML=ev?`${ev.filter(e=>e.kind==="admit").length} / ${ev.filter(e=>e.kind==="reject").length}`:np;
 const bv=$("bal");if(pos){const tot=(pos.realized_pnl_sol||0)+pos.open.reduce((a,o)=>a+(o.unrealized_pnl_sol||0),0);$("balK").innerHTML='Paper P&amp;L <span class="dsk">DESK</span>';bv.textContent=sol(tot);bv.className="v "+(tot>=0?"up":"dn");bv.title=pos.as_of?"as of "+hms(pos.as_of*1000):""}
 else{$("balK").textContent="Paper P&L";bv.textContent="–";bv.className="v";bv.title="not provided by the desk"}
 const sym=m=>{const t=S.tokens.find(x=>x.mint===m);return t?t.sym:m?shortMint(m):""};
 const last=(ev||[]).filter(e=>/admit|reject|entry|exit/.test(e.kind)).slice(-1)[0],v=$("verdict");
 if(s.halt&&s.halt.halted){v.className="vtag REJECT";v.textContent="HALTED";$("vWho").textContent="ALARM";$("vWhy").textContent=s.halt.reason||"The desk is halted."}
 else if(last){const tg=TAGOF[last.kind];v.className="vtag "+tg;v.textContent=tg;$("vWho").textContent=`${last.agent} · ${sym(last.mint)}`;$("vWhy").textContent=last.text}
 else{v.className="vtag WAITING";v.textContent="WAITING";$("vWho").textContent="";$("vWhy").textContent=ev?"No decisions yet in this run.":"Desk events not provided by the desk."}
 $("log").innerHTML=!ev?'<div class="empty">Desk log not provided by the desk.</div>':ev.slice().reverse().map(e=>{const tg=TAGOF[e.kind];
  return`<div class="e"><span class="t num">${hhmm(e.t*1000)}</span><span style="color:${(BOT[e.agent]||{}).c||"#E6EDF3"}">${esc(e.agent)}</span><span class="tag ${tg}">${tg}</span><span class="dim"><b class="mono" style="color:var(--txt)">${esc(sym(e.mint))}</b>${e.mint?" · ":""}${esc(e.text)}</span><span></span></div>`}).join("")||'<div class="empty">No desk events yet.</div>';
 $("logSum").textContent=ev&&ev.length?`${ev[ev.length-1].agent} ${TAGOF[ev[ev.length-1].kind]}`:"";
 if(!pos){$("ent").innerHTML='<tr><td colspan=6 class="empty">Paper entries not provided by the desk.</td></tr>';$("entSum").textContent="";}
 else{const rows=[...S.open,...S.closed].slice(0,8);
  $("ent").innerHTML=rows.map(o=>{const t=S.tokens.find(x=>x.mint===o.mint),px=o.exit??(t&&t.price),mv=px!=null?(px/o.entry-1)*100:null,res=o.pnl??o.unreal;
   const be=o.stop&&Math.abs(o.stop/o.entry-1)<0.002,plan=o.exit!=null?esc(o.why):(o.armed?`trail ${o.trail??TRAIL}%`:`next TP +${TIERS[o.tier]??"–"}%`)+(o.stop?(be?" · break-even stop":` · stop ${fp(o.stop)}`):"");
   return`<tr><td class="num">${o.t?hhmm(o.t):"–"}</td><td><b>${esc(o.sym)}</b> <span class="mute mono" style="font-size:10px">${shortMint(o.mint)}</span></td><td class="n num">${fp(o.entry)}</td><td class="n num ${mv==null?"":mv>=0?"up":"dn"}">${mv==null?"–":pct(mv)}</td><td class="dim">${plan}</td><td class="n num ${res==null?"":res>=0?"up":"dn"}">${o.exit!=null?"":"open "}${res==null?"–":sol(res)}</td></tr>`}).join("")||'<tr><td colspan=6 class="empty">No paper entries yet.</td></tr>';
  $("entSum").textContent=`${S.open.length} open · ${S.closed.length} closed · SOL`}
 $("note").innerHTML=`Memecoin Desk data from the desk's own file (run ${esc(s.source.run_id||"?")}, update ${s.seq}, written ${hms(s.generated*1000)})${r.why?" · <span class=\"amb\">"+esc(r.why)+"</span>":""}${s.missing.length?" · not provided: "+s.missing.join(", "):""}. Desk prices are in SOL; trending pools (LIVE) are in USD from GeckoTerminal and DexScreener. Paper money only. Data: <a href="https://www.geckoterminal.com" target="_blank" rel="noopener">GeckoTerminal</a>, <a href="https://dexscreener.com" target="_blank" rel="noopener">DexScreener</a>.`}
// ---------- bottom status bar (six plain boxes; the coin details sit behind the toggle) and the scouted list
S.netOk=0;S.netFail=0;
function box(k,c,v,tip){return`<div class="b" title="${esc(tip||"")}"><span class="dot ${c}"></span><span class="k">${k}</span><span class="v">${esc(v)}</span></div>`}
function statusBoxes(){const now=Date.now(),r=S.deskRes,dk=!S.demo&&r&&r.ok?r.snapshot:null,ev=dk&&dk.events||[],recent=ev.filter(e=>now/1000-e.t<=900),hour=ev.filter(e=>now/1000-e.t<=3600);
 if(S.demo){const real=S.closed.reduce((a,o)=>a+o.pnl,0),unreal=S.open.reduce((a,o)=>{const t=S.tokens.find(x=>x.mint===o.mint);return a+o.size*(t.price/o.entry-1)},0),tot=real+unreal;
  return[box("Run","a","DEMO","Made-up run to preview the layout"),box("Safety","a",`${S.admit} passed · ${S.reject} rejected`,"DEMO"),box("Feed","",`offline in DEMO`),box("Network","","offline in DEMO"),
   box("Alarms","g","none","DEMO"),box("P&L",tot>=0?"g":"r",sol(tot),"DEMO paper P&L")]}
 const run=!dk?box("Run",r&&r.state==="unsupported"?"r":"",r&&r.state==="unsupported"?"format not supported":"no desk data",r&&r.detail||"Waiting for the Memecoin Desk's file")
  :dk.halt&&dk.halt.halted?box("Run","r","HALTED",dk.halt.reason):box("Run",r.stale?"a":"g",(r.stale?"stale · ":"live · ")+(r.age_s<90?r.age_s+"s":Math.round(r.age_s/60)+" min"),"run "+(dk.source.run_id||"?")+(r.why?" · "+r.why:""));
 const vs=dk&&dk.agents?dk.agents.VAULT:null,adm=recent.filter(e=>e.kind==="admit").length,rej=recent.filter(e=>e.kind==="reject").length;
 const safety=!dk?box("Safety","","–","No desk data"):vs&&vs.status==="halted"?box("Safety","r","VAULT halted",vs.detail):box("Safety",vs&&vs.status!=="unknown"?"g":"a",`${adm} passed · ${rej} rejected (15 min)`,"VAULT safety checks in the last 15 minutes");
 const fresh=S.liveAt&&now-S.liveAt<=LIVE_STALE&&!S.liveStale,feed=!S.liveAt?box("Feed",S.liveErr?"r":"a",S.liveErr?"no prices":"connecting…",S.liveErr):box("Feed",fresh?"g":"a",(fresh?"prices ":"stale · ")+hms(S.liveAt),"DexScreener live prices, GeckoTerminal candles");
 const net=S.netFail&&!S.netOk?box("Network","r","can't reach the desk server"):box("Network",S.netFail?"a":"g",S.netFail?"some sources failing":"connected",`${S.netOk} ok · ${S.netFail} failed in the last minute`);
 const al=hour.filter(e=>e.kind==="alarm"||e.kind==="halt"),alarms=!dk?box("Alarms","","–","No desk data"):dk.halt&&dk.halt.halted?box("Alarms","r","halted",dk.halt.reason):box("Alarms",al.length?"a":"g",al.length?`${al.length} in the last hour`:"none",al.length?al[al.length-1].text:"");
 const pos=dk&&dk.positions,tot=pos?(pos.realized_pnl_sol||0)+pos.open.reduce((a,o)=>a+(o.unrealized_pnl_sol||0),0):null;
 const pnl=tot==null?box("P&L","","–",dk?"not provided by the desk":"No desk data"):box("P&L",tot>=0?"g":"r",sol(tot),`${pos.open.length} open · ${pos.closed_recent.length} recently closed`);
 return[run,safety,feed,net,alarms,pnl]}
function setHTML(el,h){if(el._h!==h){el._h=h;el.innerHTML=h}}      // rebuild only on change, so keyboard focus stays put
function drawStat(){setHTML($("statB"),statusBoxes().join(""))}
function toggleDet(){const st=$("strip"),b=$("detBtn");st.hidden=!st.hidden;document.querySelector(".wrap").classList.toggle("det",!st.hidden);b.textContent=st.hidden?"Details":"Hide details";b.setAttribute("aria-expanded",String(!st.hidden));if(!st.hidden)drawStrip()}
// Scouted: coins the desk observed in the last 15 minutes (newest first); before the desk shares data, the trending pools, labelled as such.
function scouted(){const now=Date.now()/1000,r=S.deskRes,dk=!S.demo&&r&&r.ok?r.snapshot:null;
 if(S.demo)return{desk:false,list:S.tokens.map(t=>({mint:t.mint}))};
 if(dk&&dk.events){const seen=new Set(),out=[];for(const e of dk.events.slice().reverse())if(e.mint&&e.kind==="observe"&&now-e.t<=900&&!seen.has(e.mint)){seen.add(e.mint);out.push({mint:e.mint,t:e.t})}return{desk:true,list:out}}
 return{desk:false,list:S.tokens.filter(t=>!t.desk).map(t=>({mint:t.mint}))}}
function drawScout(){const sc=scouted(),box=$("scout");$("scoutSum").textContent=S.demo?"DEMO":sc.desk?"last 15 min":"trending (no desk data)";
 if(!sc.list.length){setHTML(box,`<div class="empty">${S.demo?"Made-up tokens are in the strip below.":sc.desk?"Nothing scouted in the last 15 minutes.":esc(S.liveErr||"Waiting for data…")}</div>`);return}
 setHTML(box,sc.list.slice(0,12).map(x=>{const t=S.tokens.find(y=>y.mint===x.mint)||{},c=t.chg24;
  return`<div class="row${x.mint===S.sel?" on":""}" tabindex="0" role="button" onclick="scoutPick('${x.mint}')" onkeydown="if(event.key==='Enter')scoutPick('${x.mint}')" title="${x.mint}">
   <span class="s">${esc(t.sym||shortMint(x.mint))}<small>${shortMint(x.mint)}</small></span><span class="c ${c==null?"mute":c>=0?"up":"dn"}">${c==null?"–":pct(c)} 24h</span>
   <span class="m"><span>mcap ${t.mcap==null?"–":usdK(t.mcap)}</span><span class="when">${x.t?hhmm(x.t*1000):""}</span></span></div>`}).join(""))}
async function scoutPick(m){if(S.tokens.find(t=>t.mint===m)){pick(m);drawScout();return}$("findIn").value=m;await findAddr({preventDefault(){}});drawScout()}
function startLive(){$("find").hidden=false;$("find").addEventListener("submit",findAddr);loadDesk();setInterval(loadDesk,5000);loadTrending();
 setInterval(loadTrending,300000);setInterval(loadLive,LIVE_MS);setInterval(loadCandles,10000);setInterval(drawChart,5000)}
function loop(){drawWheel();if(run&&!run.done&&stepIndex()>=STEPS.length)finishRun();if(run&&!run.done)render();CALM?setTimeout(()=>requestAnimationFrame(loop),STEP_S*500):requestAnimationFrame(loop)}
async function boot(){let info={};try{info=await j("/api/info")}catch(e){}S.demo=!!info.demo||P.get("demo")==="1";
 if(matchMedia("(max-width:900px)").matches)$("logbox").open=false;
 if(S.demo){S.tokens=demoTokens();for(const t of S.tokens)for(const f of ["1m","5m"])S.candles[t.mint+"|"+f]=demoCandles(t,f);S.sel=S.tokens[1].mint}
 buildStrip();drawStrip();drawChart();render();drawStat();drawScout();setInterval(()=>{drawStat();drawScout()},2000);requestAnimationFrame(loop);
 // DEMO stays offline however it was opened (--demo or ?demo=1): no Market Mode requests at all.
 if(S.demo)modeOffline();else{loadMode();setInterval(loadMode,10000);setInterval(drawMode,5000);startLive()}
 if(S.demo){startRun();setInterval(()=>{if(!run||run.done)startRun()},STEPS.length*STEP_S*1000+1400);
  setInterval(()=>{demoWiggle();manageExits();drawChart();drawStrip();render()},2000)}}
window.addEventListener("resize",()=>{drawChart();drawWheel()});boot();
</script></body></html>
"""

if __name__ == "__main__":
    main()
