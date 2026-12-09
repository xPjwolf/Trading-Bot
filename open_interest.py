"""
open_interest.py - futures data from Coinalyze (free API key) for BTC, ETH, SOL and ZEC, summed/averaged across
the big perpetual futures markets (Binance, Bybit, OKX, Bitget, Hyperliquid, Deribit, BitMEX):

  * open interest (USD)
  * futures volume and buy volume (BTC)  -> also gives buy/sell delta
  * liquidations, longs and shorts (USD)
  * funding rate (% per 8 hours, weighted by each market's open interest)

Used by terminal.py (keep it in the same folder). Everything is saved under data/ so history keeps
growing past what Coinalyze keeps itself (~1,500 points per short timeframe). Requests are paced to
stay under Coinalyze's limit of 40 per minute - every market in a request counts as one call, so:
  * BTC keeps its 8 markets (so its saved history stays consistent); ETH/SOL/ZEC track their top 4.
  * 1-minute futures data is collected for BTC only, every 90 seconds. The other coins use 5-minute data.
  * 5-minute data is pulled for every coin ~40s after each 5-minute candle closes (the bots need that delta),
    volume first; slower data (1-hour, daily) fills in around it.
BTC's files stay where they always were (data/open_interest/...); other coins go to data/futures/<COIN>/...

Your API key lives in coinalyze_key.txt next to this file. Get one free at coinalyze.net (sign up,
then open the API section of your account).
"""

import collections
import threading
import time
from pathlib import Path

import coins as C

import numpy as np
import pandas as pd
import requests

from safe_io import atomic_replace, quarantine

HERE = Path(__file__).resolve().parent
KEY_FILE = HERE / "coinalyze_key.txt"
BASE = "https://api.coinalyze.net/v1"

PREFERRED_EXCHANGES = ["Binance", "Bybit", "OKX", "Bitget", "Hyperliquid", "Deribit", "BitMEX"]
MAX_SYMBOLS = 8
CALLS_PER_MINUTE = 36          # Coinalyze allows 40; keep a little headroom. Each symbol in a request = 1 call.
HOURLY_FUNDING = ("hyperliquid",)   # these charge funding every hour; scaled x8 to match the usual 8h rate

DENOM = {}                     # symbol -> how Coinalyze counts its volume (BASE_ASSET = coins, QUOTE_ASSET = USD)
EXCHANGE_OF = {}               # symbol -> exchange name
SYMBOLS = {}                   # coin -> [Coinalyze symbols tracked]
META_FILE = HERE / "data" / "futures_markets.json"   # remembers the above so the backtester can use it offline
try:
    import json as _json
    _meta = _json.loads(META_FILE.read_text(encoding="utf-8"))
    DENOM.update(_meta.get("denom", {}))
    EXCHANGE_OF.update(_meta.get("exchange", {}))
    SYMBOLS.update(_meta.get("symbols", {}))
except Exception:
    pass

# interval: (seconds per bar, how far back to ask for on the first download)
INTERVALS = {"1min": (60, 1500 * 60), "5min": (300, 1500 * 300), "1hour": (3600, 1500 * 3600),
             "daily": (86400, 2000 * 86400)}
REFRESH = {"1min": 90, "5min": 300, "1hour": 1800, "daily": 3600}
ALIGN_5MIN_S = 40              # 5-minute data is pulled this many seconds after each 5-minute candle closes

# Each feed: Coinalyze endpoint, folder, columns, which intervals to collect
FEEDS = {
    "oi":      dict(path="open-interest-history", folder="open_interest", cols=["oi"],
                    intervals=["1min", "5min", "1hour", "daily"], usd=True),
    "volume":  dict(path="ohlcv-history", folder="futures_volume", cols=["v", "bv"],
                    intervals=["1min", "5min", "1hour", "daily"], usd=False),
    "liq":     dict(path="liquidation-history", folder="liquidations", cols=["long", "short"],
                    intervals=["1min", "5min", "1hour", "daily"], usd=True),
    "funding": dict(path="funding-rate-history", folder="funding", cols=["rate"],
                    intervals=["5min", "1hour", "daily"], usd=False),   # funding moves slowly: no 1-minute
}
LABELS = {"oi": "open interest", "volume": "volume", "liq": "liquidations", "funding": "funding"}

# chart timeframe -> (stored interval to use, bucket size in ms to combine into)
TF_SOURCE = {
    "1m": ("1min", 60_000), "5m": ("5min", 300_000), "15m": ("5min", 900_000), "30m": ("5min", 1_800_000),
    "1h": ("1hour", 3_600_000), "4h": ("1hour", 14_400_000), "1d": ("daily", 86_400_000),
    "1w": ("daily", 7 * 86_400_000),
}
WEEK_MS, MONDAY_OFFSET = 7 * 86_400_000, 4 * 86_400_000

STATUS = {"state": "no_key", "message": "Add your free Coinalyze API key to see futures data.", "markets": [],
          "coins": {}}         # coin -> {"markets": [...], "ready": bool}
_lock = threading.Lock()
_key_generation = [0]          # bumps every time Save is clicked, so even the same key gets re-checked
_cache = {}                    # (coin, feed, interval) -> DataFrame(t, symbol, *cols)
_stamp = {}                    # (coin, feed, interval) -> bumped every time that table is replaced (new data)
_settled = {}                  # (coin, feed, interval) -> bars ending at or before this time (ms) were already over
                               # when we last pulled them; the newest bar of a pull is usually still being filled in
SETTLE_S = 15                  # a bar counts as finished only if it closed at least this long before the pull
_calls = collections.deque()   # timestamps of recent API calls (for pacing)
_funding_scale = [None]        # 100 if Coinalyze sends fractions (0.0001), 1 if already percent (0.01)


def say(msg):
    print(f"{time.strftime('%I:%M:%S %p')}  futures data: {msg}", flush=True)


def set_status(state, message, log=True):
    changed = (STATUS.get("state"), STATUS.get("message")) != (state, message)
    STATUS.update(state=state, message=message)
    if log and changed and message:
        say(message)


def read_key():
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def save_key(key: str):
    KEY_FILE.write_text(key.strip(), encoding="utf-8")
    _key_generation[0] += 1
    set_status("checking", "New key saved - checking it with Coinalyze...")


class RateLimited(Exception):
    def __init__(self, wait):
        self.wait = wait


class KeyRejected(Exception):
    """Coinalyze said no to the key (HTTP 401/403). Its own type: a Windows "file in use" error while saving
    (PermissionError) must never be mistaken for a bad key - that used to stop futures data until the key was
    saved again."""


RETRY_S = (20, 60, 180, 600)   # one task that keeps failing waits longer each time - the others carry on


def pace(n_calls):
    """Wait until making n_calls more requests keeps us under the per-minute limit."""
    while True:
        now = time.time()
        while _calls and now - _calls[0] > 60:
            _calls.popleft()
        if len(_calls) + n_calls <= CALLS_PER_MINUTE:
            _calls.extend([now] * n_calls)
            return
        time.sleep(max(0.5, 60 - (now - _calls[0]) + 0.2))


def call(path, key, n_calls=1, **params):
    pace(n_calls)
    # the key goes in both the header and the query string (Coinalyze accepts either)
    r = requests.get(f"{BASE}/{path}", params={**params, "api_key": key}, headers={"api_key": key}, timeout=30)
    if r.status_code == 429:
        raise RateLimited(int(float(r.headers.get("Retry-After", "10"))) + 1)
    if r.status_code in (401, 403):
        detail = r.text.strip()[:200]
        raise KeyRejected(f"Coinalyze rejected the key (HTTP {r.status_code}: {detail or 'no details'}). "
                              "Check it's complete; brand-new keys can take a minute to activate - then click Save again.")
    if not r.ok:
        raise RuntimeError(f"Coinalyze returned HTTP {r.status_code} for {path}: {r.text.strip()[:200]}")
    return r.json()


def coin_intervals(coin, feed):
    """Intervals collected for this coin and feed (1-minute only where the coin is set up for it)."""
    iv = FEEDS[feed]["intervals"]
    if not C.COINS[coin]["futures_1m"]:
        iv = [i for i in iv if i != "1min"]
        if feed == "funding":                             # funding barely moves - hourly is plenty for the new coins
            iv = [i for i in iv if i != "5min"]
    return iv


def pick_symbols(key, coins=None):
    """Choose the perpetual markets to track for every coin (one 'future-markets' call for all of them).
    Returns {coin: [(symbol, exchange name), ...]}."""
    coins = coins or C.ORDER
    exchanges = {e["code"]: e["name"] for e in call("exchanges", key)}
    all_markets = [m for m in call("future-markets", key) if m.get("is_perpetual")]

    def exchange_of(m):                                   # symbols end in an exchange code, e.g. ".A"
        code = m["symbol"].rsplit(".", 1)[-1]
        return str(exchanges.get(code) or exchanges.get(m.get("exchange")) or m.get("exchange") or "")

    out = {}
    for coin in coins:
        markets = [m for m in all_markets if m.get("base_asset") == coin]
        chosen = []
        for name in PREFERRED_EXCHANGES:
            mine = [m for m in markets if name.lower() in exchange_of(m).lower()]
            # one stablecoin-margined (USDT/USDC) and, for BTC, one coin-margined perpetual where it exists
            stable = [m for m in mine if m.get("margined") == "STABLE" and m.get("quote_asset") in ("USDT", "USD", "USDC")]
            stable.sort(key=lambda m: (m.get("quote_asset") != "USDT",))
            coin_m = [m for m in mine if m.get("margined") != "STABLE"] if coin == "BTC" else []
            for group in (stable[:1], coin_m[:1]):
                for m in group:
                    chosen.append((m["symbol"], name))
                    DENOM[m["symbol"]] = m.get("oi_lq_vol_denominated_in") or "BASE_ASSET"
                    EXCHANGE_OF[m["symbol"]] = name
        out[coin] = chosen[:C.COINS[coin]["futures_markets"]]
        SYMBOLS[coin] = [s for s, _ in out[coin]]
    try:
        import json
        META_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = META_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"denom": DENOM, "exchange": EXCHANGE_OF, "symbols": SYMBOLS}), encoding="utf-8")
        atomic_replace(tmp, META_FILE)
    except Exception:
        pass
    return out


# ---------------- storage ----------------

def path_for(feed, interval, coin="BTC"):
    if coin == "BTC":                                     # BTC keeps its original location
        return HERE / "data" / FEEDS[feed]["folder"] / f"{interval}.parquet"
    return HERE / "data" / "futures" / coin / FEEDS[feed]["folder"] / f"{interval}.parquet"


def load(feed, interval, coin="BTC"):
    k = (coin, feed, interval)
    if k not in _cache:
        p = path_for(feed, interval, coin)
        df = None
        if p.exists():
            try:
                df = pd.read_parquet(p)
            except Exception:                             # cut short by a crash: set aside, download the lookback again
                quarantine(p, HERE / "data")
        _cache[k] = df if df is not None else pd.DataFrame(columns=["t", "symbol"] + FEEDS[feed]["cols"])
    return _cache[k]


def rows_from(feed, item):
    """Turn one market's Coinalyze history into rows for our table (with unit conversions)."""
    sym = item.get("symbol")
    out = []
    for h in (item.get("history") or []) if sym else []:
        try:
            t = int(h["t"]) * 1000
            row = _row(feed, sym, t, h)
        except (KeyError, TypeError, ValueError):
            continue                                      # one malformed bar: skip it, keep the rest
        if row is not None and all(np.isfinite(x) for x in row[2:]):
            out.append(row)
    return out


def _row(feed, sym, t, h):
    """One Coinalyze bar as a table row (with unit conversions), or None if it should be left out."""
    if feed == "oi":
        return (t, sym, float(h["c"]))
    if feed == "volume":                                  # convert everything to coins (BTC, ETH, ...)
        v, bv, c = float(h.get("v") or 0), float(h.get("bv") or 0), float(h.get("c") or 0)
        denom = DENOM.get(sym, "BASE_ASSET")
        if denom == "QUOTE_ASSET":
            if c <= 0:
                return None
            v, bv = v / c, bv / c
        elif denom != "BASE_ASSET":
            return None                                   # unknown unit: leave it out rather than guess
        return (t, sym, v, bv)
    if feed == "liq":                                     # l = longs liquidated, s = shorts liquidated (USD)
        return (t, sym, float(h.get("l") or 0), float(h.get("s") or 0))
    if feed == "funding":
        return (t, sym, float(h["c"]))
    return None


def fetch(key, symbols, feed, interval, coin="BTC"):
    spec = FEEDS[feed]
    bar_s, lookback_s = INTERVALS[interval]
    now = int(time.time())
    old = load(feed, interval, coin)
    start = now - lookback_s
    if len(old) and set(symbols) <= set(old["symbol"].unique()):
        start = max(start, int(old["t"].max()) // 1000 - 3 * bar_s)   # overlap a little; latest bar is still moving
    # else: a market we haven't saved before (Coinalyze listed a new one, or the top markets changed) - ask for
    # the full lookback once so the new market has history too (same cost: calls count markets, not bars)
    params = {"symbols": ",".join(symbols), "interval": interval, "from": start, "to": now}
    if spec["usd"]:
        params["convert_to_usd"] = "true"
    rows = []
    for item in call(spec["path"], key, n_calls=len(symbols), **params):
        rows += rows_from(feed, item)
    new = pd.DataFrame(rows, columns=["t", "symbol"] + spec["cols"])
    df = pd.concat([d for d in (old, new) if len(d)]) if len(old) or len(new) else new
    df = df.drop_duplicates(["t", "symbol"], keep="last").sort_values("t").reset_index(drop=True)
    p = path_for(feed, interval, coin)
    p.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(p.with_suffix(".tmp"), index=False)
    atomic_replace(p.with_suffix(".tmp"), p)              # retries while the backup has the file open
    with _lock:
        _cache[(coin, feed, interval)] = df
        _stamp[(coin, feed, interval)] = _stamp.get((coin, feed, interval), 0) + 1
        _settled[(coin, feed, interval)] = (now - SETTLE_S) * 1000
    return len(new)


def settled_until(feed, interval, coin="BTC"):
    """Bars that END at or before this time (ms) were complete when we last pulled them. Coinalyze also returns the
    bar that is still forming (a 5-minute bar pulled 40s after the last close holds just 40s of trades), so a bot
    must never judge a candle on a bar that ends after this. 0 = not pulled since the terminal started."""
    with _lock:
        return _settled.get((coin, feed, interval), 0)


# ---------------- background worker ----------------

PRIORITY = {"volume": 0, "oi": 1, "liq": 2, "funding": 3}


def next_due(interval, now):
    """When this interval's data should be pulled next. 5-minute data lines up with candle closes."""
    if interval == "5min":
        return (now // 300 + 1) * 300 + ALIGN_5MIN_S
    return now + REFRESH[interval]


def all_tasks(symbols):
    return [(coin, f, i) for coin in C.ORDER if symbols.get(coin) for i in INTERVALS for f in FEEDS
            if i in coin_intervals(coin, f)]


def pick_next(todo):
    """Most urgent first: delta (5-minute volume) for every coin, then BTC's 1-minute data, then the rest."""
    rank = {"5min": 0, "1min": 1, "1hour": 2, "daily": 3}
    return sorted(todo, key=lambda t: (rank[t[2]], PRIORITY[t[1]], C.ORDER.index(t[0])))


def worker():
    """Runs forever in the background (started by terminal.py)."""
    symbols, last, due = {}, None, {}
    backoff, fails = {}, {}                               # task -> retry not before (s) / failures in a row
    say("started")
    while True:
        key = read_key()
        if not key:
            set_status("no_key", "Add your free Coinalyze API key to see futures data.", log=False)
            time.sleep(3)
            continue
        current = (key, _key_generation[0])
        if current != last:                               # new key, or Save clicked again: start fresh
            symbols, due, last = {}, {}, current
            backoff, fails = {}, {}
        task = None
        try:
            if not symbols:
                set_status("checking", "Connecting to Coinalyze...")
                picked = pick_symbols(key)
                if not picked.get("BTC"):
                    raise RuntimeError("Couldn't find BTC perpetual markets on Coinalyze.")
                symbols = {c: [s for s, _ in v] for c, v in picked.items() if v}
                STATUS["markets"] = sorted({name for _, name in picked["BTC"]})
                for coin in C.ORDER:
                    STATUS["coins"][coin] = dict(markets=sorted({n for _, n in picked.get(coin, [])}), ready=False)
                say("key accepted - " + "; ".join(f"{c}: {len(symbols.get(c, []))} markets" for c in C.ORDER))
                missing = [c for c in C.ORDER if not symbols.get(c)]
                if missing:
                    say(f"no perpetual futures markets found for {', '.join(missing)} - futures panels stay empty for them")
            tasks = all_tasks(symbols)
            first_pass = not all(t in due for t in tasks)  # some history not downloaded yet
            now = time.time()
            todo = pick_next([t for t in tasks if now >= due.get(t, 0) and now >= backoff.get(t, 0)])
            if todo:
                task = todo[0]
                coin, feed, interval = task                   # one task per loop, so urgent work never waits long
                if first_pass and STATUS["state"] != "ok":
                    left = sum(1 for t in tasks if t not in due)
                    set_status("checking", f"Downloading futures history ({left} left: {coin} {LABELS[feed]}, {interval})...")
                got = fetch(key, symbols[coin], feed, interval, coin)
                backoff.pop(task, None)
                fails.pop(task, None)
                fresh = (coin, feed, interval) not in due
                due[(coin, feed, interval)] = next_due(interval, time.time())
                if fresh:
                    say(f"  {coin} {LABELS[feed]} {interval}: {got} data points")
                if all((coin, f, i) in due for f in FEEDS for i in coin_intervals(coin, f)):
                    STATUS["coins"].setdefault(coin, {})["ready"] = True
                # live as soon as every coin's current (5-minute, and BTC 1-minute) data is in; older hourly/daily
                # history keeps downloading in the background around the regular refreshes
                core = [t for t in tasks if t[2] in ("5min", "1min")]
                if STATUS["state"] != "ok" and all(t in due for t in core):
                    set_status("ok", "", log=False)
                    say("futures data is live for " + ", ".join(c for c in C.ORDER if symbols.get(c)) +
                        " (older hourly/daily history still filling in)")
                if first_pass and all(t in due for t in tasks):
                    say("all futures history downloaded")
                if len(todo) > 1:
                    continue                              # more is due right now - keep going (the pacer keeps us legal)
            if STATUS["state"] != "ok" and all(t in due for t in tasks):
                set_status("ok", "", log=False)
        except RateLimited as e:
            say(f"rate limit reached, waiting {e.wait}s")
            time.sleep(e.wait)
            continue
        except KeyRejected as e:
            set_status("bad_key", str(e))
            gen = _key_generation[0]
            while read_key() == key and _key_generation[0] == gen:   # wait for a new key or another Save
                time.sleep(2)
            continue
        except Exception as e:                            # network blip etc.: keep going
            if task is not None:
                # only THIS download waits (longer each time it fails); every other coin/feed carries on. Before,
                # one download that kept failing (say one market Coinalyze stopped serving) held up all the others,
                # including every coin's delta.
                n = fails[task] = fails.get(task, 0) + 1
                wait = RETRY_S[min(n, len(RETRY_S)) - 1]
                backoff[task] = time.time() + wait
                if STATUS["state"] != "ok":
                    set_status("error", f"Coinalyze problem ({type(e).__name__}: {str(e)[:160]}) - retrying", log=False)
                if n in (1, 3) or n % 10 == 0:
                    say(f"{task[0]} {LABELS[task[1]]} {task[2]}: Coinalyze problem ({type(e).__name__}: "
                        f"{str(e)[:120]}) - trying that again in {wait}s, the rest carries on")
                time.sleep(2)
                continue
            msg = f"Coinalyze problem ({type(e).__name__}: {str(e)[:160]}) - retrying in 20s"
            if STATUS["state"] == "ok":
                say(msg)
            else:
                set_status("error", msg)
            time.sleep(20)
            continue
        time.sleep(2)


# ---------------- series for the chart ----------------

def _buckets(index_ms, bucket):
    off = MONDAY_OFFSET if bucket == WEEK_MS else 0
    return (index_ms - off) // bucket * bucket + off


def _get(feed, tf, coin="BTC"):
    interval, bucket = TF_SOURCE.get(tf, ("5min", 900_000))
    have = coin_intervals(coin, feed)
    if interval not in have:
        if tf == "1m" and interval in FEEDS[feed]["intervals"]:
            # this feed normally has 1-minute bars, but they're BTC-only (rate limit): show nothing rather than
            # 5-minute values stretched over 1-minute candles
            return pd.DataFrame(columns=["t", "symbol"] + FEEDS[feed]["cols"]), bucket
        interval = have[0]                                # e.g. funding never has 1-minute data -> use 5-minute
    with _lock:
        return _tracked(load(feed, interval, coin), coin).copy(), bucket


def _tracked(df, coin):
    """Only the markets we track now. If the list of markets changes (one delisted, a new one in the top 4), the
    saved file still holds the old market's rows; counting it would make every time look incomplete ("not every
    market reported") and the delta / open interest would vanish."""
    syms = SYMBOLS.get(coin)
    if not syms or df.empty:
        return df
    mine = df[df["symbol"].isin(syms)]
    return mine if len(mine) else df


_memo = {}                     # (function, tf, coin) -> (data version, result): the series below are rebuilt only
                               # when new futures data has arrived, not on every request / bot check


def _resolve(feed, tf, coin):
    interval = TF_SOURCE.get(tf, ("5min", 900_000))[0]
    have = coin_intervals(coin, feed)
    if interval not in have and have:
        interval = have[0]
    return interval


def _version(feeds, tf, coin):
    out = []
    with _lock:
        for feed in feeds:
            k = (coin, feed, _resolve(feed, tf, coin))
            out.append((feed, k in _cache, _stamp.get(k, 0)))
    return tuple(out)


def _memoized(feeds):
    """Cache a series function's answer until its data changes (callers only read the returned list)."""
    def wrap(fn):
        def inner(tf, coin="BTC"):
            key = (fn.__name__, tf, coin)
            ver = _version(feeds, tf, coin)
            hit = _memo.get(key)
            if hit is not None and hit[0] == ver:
                return hit[1]
            res = fn(tf, coin)
            if ver == _version(feeds, tf, coin):          # data didn't change while we were computing
                _memo[key] = (ver, res)
            return res
        inner.__name__, inner.__doc__ = fn.__name__, fn.__doc__
        return inner
    return wrap


@_memoized(("oi",))
def series(tf, coin="BTC"):
    """Total open interest (USD) per candle: [[bucket_start_ms, oi], ...]."""
    df, bucket = _get("oi", tf, coin)
    if df.empty:
        return []
    # one column per market; carry each market's last value forward so a late update doesn't dip the total
    wide = df.pivot_table(index="t", columns="symbol", values="oi", aggfunc="last").sort_index().ffill()
    total = wide.dropna().sum(axis=1)                      # only times where every market has reported
    if total.empty:
        return []
    last = total.groupby(_buckets(total.index.to_series(), bucket).values).last()   # OI at the end of each candle
    return [[int(t), round(float(v), 0)] for t, v in last.items()]


@_memoized(("volume",))
def volume_series(tf, coin="BTC"):
    """Total futures volume and buy volume (in coins) per candle: [[t, volume, buy_volume], ...]."""
    df, bucket = _get("volume", tf, coin)
    if df.empty:
        return []
    n = df["symbol"].nunique()
    per_t = df.groupby("t").agg(v=("v", "sum"), bv=("bv", "sum"), k=("symbol", "nunique"))
    per_t = per_t[per_t["k"] == n]                         # only times where every market reported
    if per_t.empty:
        return []
    agg = per_t.groupby(_buckets(per_t.index.to_series(), bucket).values)[["v", "bv"]].sum()
    return [[int(t), round(float(r.v), 3), round(float(r.bv), 3)] for t, r in agg.iterrows()]


@_memoized(("liq",))
def liq_series(tf, coin="BTC"):
    """Liquidations per candle in USD: [[t, longs_liquidated, shorts_liquidated], ...]."""
    df, bucket = _get("liq", tf, coin)
    if df.empty:
        return []
    per_t = df.groupby("t")[["long", "short"]].sum()      # a market with no liquidations simply adds 0
    agg = per_t.groupby(_buckets(per_t.index.to_series(), bucket).values).sum()
    return [[int(t), round(float(r.long), 0), round(float(r.short), 0)] for t, r in agg.iterrows()]


def _funding_pct(df):
    """Funding as % per 8 hours. Coinalyze doesn't document the unit, so detect it from the numbers:
    normal BTC funding is ~0.01% per 8h, i.e. 0.0001 as a fraction or 0.01 as a percent."""
    if _funding_scale[0] is None and len(df):
        typical = df["rate"].abs().median()
        _funding_scale[0] = 100.0 if typical < 0.002 else 1.0
        say(f"funding values look like {'fractions' if _funding_scale[0] == 100 else 'percentages'} "
            f"(typical {typical:.6f}); showing them as % per 8h")
    rate = df["rate"] * (_funding_scale[0] or 1.0)
    hourly = df["symbol"].map(lambda s: EXCHANGE_OF.get(s, "").lower() in HOURLY_FUNDING)
    return rate.where(~hourly, rate * 8)


@_memoized(("funding", "oi"))
def funding_series(tf, coin="BTC"):
    """Average funding rate (% per 8h) per candle, weighted by each market's open interest: [[t, pct], ...]."""
    df, bucket = _get("funding", tf, coin)
    if df.empty:
        return []
    df = df.assign(pct=_funding_pct(df))
    fund = df.pivot_table(index="t", columns="symbol", values="pct", aggfunc="last").sort_index().ffill()
    # weights: open interest of each market at the same resolution (fall back to equal weights)
    interval = TF_SOURCE.get(tf, ("5min", 0))[0]
    have = coin_intervals(coin, "funding")
    if interval not in have:
        interval = have[0]
    with _lock:
        oi = load("oi", interval, coin).copy()
    if len(oi):
        w = oi.pivot_table(index="t", columns="symbol", values="oi", aggfunc="last").sort_index()
        w = w.reindex(fund.index.union(w.index)).ffill().reindex(fund.index)
        w = w.reindex(columns=fund.columns)
        w = w.where(fund.notna())
        weighted = (fund * w).sum(axis=1) / w.sum(axis=1)
        avg = weighted.where(w.sum(axis=1) > 0, fund.mean(axis=1))
    else:
        avg = fund.mean(axis=1)
    avg = avg.dropna()
    if avg.empty:
        return []
    last = avg.groupby(_buckets(avg.index.to_series(), bucket).values).last()
    return [[int(t), round(float(v), 5)] for t, v in last.items()]


def summary(coin="BTC"):
    pts = series("5m", coin)
    out = dict(STATUS)
    info = STATUS.get("coins", {}).get(coin, {})
    out["coin"] = coin
    out["coin_markets"] = info.get("markets", STATUS.get("markets", []) if coin == "BTC" else [])
    out["coin_ready"] = info.get("ready", False)
    out["has_1m"] = C.COINS[coin]["futures_1m"]
    if pts:
        out["last"] = pts[-1][1]
        day_ago = pts[-1][0] - 86_400_000
        prior = [v for t, v in pts if t <= day_ago]
        if prior:
            out["change24h"] = (pts[-1][1] / prior[-1] - 1) * 100
    return out
