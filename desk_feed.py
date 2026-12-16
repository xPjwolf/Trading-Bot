"""desk_feed.py - the Memecoin Desk's candle collector: one shared, keyless fetch loop for desk.py.

Why: the screen used to fetch candles whenever a page asked, so every open tab fetched on its own, every refresh pulled
300 bars again, live prices were stitched into the candles as if they were real bars, and nothing said which bars were
final, empty or missing. This module keeps one bounded store of bars and one background loop that fills it.

What it does (all free, no keys, no RPC, zero model calls; it runs whether or not Grok is working):
- Bars are keyed by chain, token (mint), pool, quote ("usd" or "sol"), interval and UTC open time, and carry their
  source, when they were observed, whether they are final, their kind and their volume unit:
    trade        a provider bar with trades
    no_trade     the provider says nothing traded (GeckoTerminal include_empty_intervals: OHLC = previous close, v = 0)
    provisional  the provider's newest bar, still open or closed too recently to trust
    rolled       a 5m/15m bar built here from complete, final 1m bars
  A live price never becomes a bar: samples only build a separate "sampled" overlay for the open interval.
  Missing intervals are reported as gaps (unknown), never filled in.
- Volume units are never guessed: currency=usd bars carry v_unit "USD"; currency=token bars carry "quote (unverified)"
  until the probe (dev/desk_feed_probe.py) shows what GeckoTerminal really returns. Nothing is labelled v_sol.
- Invalid bars (non-numbers, prices <= 0, high/low that don't contain open/close, off-grid or future times) and
  duplicates are rejected and counted.
- One loop, by priority: 0 the coin on screen, 1 open paper positions, 2 the watchlist (desk tokens, trending pools),
  3 research asked for on demand. Archived series are served from the cache only. Each series is backfilled once
  (up to 1000 1m bars, paging back once if asked for more) and then refreshed only after a bar closes, a few bars at
  a time. Pages read the store; they never trigger a fetch themselves, so many tabs cost the same as one.
- Each source has a per-minute budget; a 429 honours Retry-After (seconds or a date), other failures back off
  exponentially (5 s doubling to 5 min) and the loop keeps serving what it has, marked stale.
- The store is bounded (series and bars per series). With cache_dir it is also kept in one SQLite file there (desk
  data only, never data/ or run records), so a restart doesn't refetch history.
- replay(asof) returns only bars that had closed by then: no provisional or sampled bars, nothing from the future.
"""
import email.utils
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request

CHAIN = "solana"
INTERVALS = {"1m": 60, "5m": 300, "15m": 900}
WSOL = "So11111111111111111111111111111111111111112"      # wrapped SOL: a pool quoted in it has SOL prices
GT = "https://api.geckoterminal.com/api/v2"
DS = "https://api.dexscreener.com"
GT_ACCEPT = "application/json;version=20230302"
USER_AGENT = "trading-desk/1.0"
FINAL_LAG_S = 120              # a bar is final once it closed this long before it was observed
REFRESH_S = {0: 60, 1: 60, 2: 300, 3: None}               # seconds between refreshes by priority (3 = once)
INTEREST_TTL_S = {0: 45, 1: 120, 2: 900, 3: 600}          # an interest nobody renews lapses (series stays, cache-only)
BUDGET = {"gt": 6, "ds": 60}   # calls a minute (GeckoTerminal keyless is 5-30/min by its own docs; DEX Screener 300)
BACKOFF_S = (5, 300)           # first and longest wait after a failure
MAX_SERIES, MAX_BARS = 64, 1500
PRIORITY_NAMES = {0: "visible", 1: "position", 2: "watchlist", 3: "research"}


class RateLimited(Exception):
    def __init__(self, retry_after=None):
        super().__init__("429")
        self.retry_after = retry_after


def retry_after_s(value, now):
    """A Retry-After header (seconds, or an HTTP date) -> seconds to wait, or None."""
    if not value:
        return None
    value = str(value).strip()
    if value.isdigit():
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - now)
    except (TypeError, ValueError, IndexError):
        return None


def http_fetch(url, headers):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited(retry_after_s(e.headers.get("Retry-After"), time.time())) from e
        raise


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def check_bar(row, sec, now):
    """[t, o, h, l, c, v] -> a clean list, or None when the bar is invalid."""
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    v = [_f(x) for x in row[:6]]
    if None in v:
        return None
    t, o, h, lo, c, vol = v
    t = int(t)
    if t <= 0 or t % sec or t > now or min(o, h, lo, c) <= 0 or vol < 0:
        return None
    if h < max(o, c, lo) or lo > min(o, c, h):
        return None
    return [t, o, h, lo, c, vol]


class Series:
    """The bars of one pool, quote and interval, oldest first, bounded."""

    def __init__(self, key):
        self.key = key                        # (chain, mint, pool, quote, interval)
        self.bars = {}                        # t_open -> bar dict
        self.backfilled = False
        self.last_fetch = 0.0
        self.last_ok = 0.0
        self.samples = []                     # (t, price) live samples for the open interval only
        self.last_used = 0.0

    @property
    def sec(self):
        return INTERVALS[self.key[4]]

    def ordered(self):
        return [self.bars[t] for t in sorted(self.bars)]

    def gaps(self):
        """Missing intervals between the first and last bar: [[from_t_open, to_t_open], ...] (unknown, not filled)."""
        ts, out = sorted(self.bars), []
        for a, b in zip(ts, ts[1:]):
            if b - a > self.sec:
                out.append([a + self.sec, b - self.sec])
        return out


class Feed:
    """The shared store and fetch loop. fetch(url, headers) -> JSON (tests replace it); clock() -> unix seconds."""

    def __init__(self, fetch=None, clock=time.time, cache_dir=None, budget=None):
        self.fetch = fetch or http_fetch
        self.clock = clock
        self.series, self.interest, self.pools = {}, {}, {}
        self.budget = dict(BUDGET, **(budget or {}))
        self.calls = {"gt": [], "ds": []}
        self.blocked = {"gt": 0.0, "ds": 0.0}
        self.fails = {"gt": 0, "ds": 0}
        self.stats = dict(calls_gt=0, calls_ds=0, rate_limited=0, failures=0, rejected=0, duplicates=0, revised=0,
                          reads=0, read_hits=0, read_misses=0, rolled_checked=0, rolled_diff_max=0.0, migrations=0)
        self.migrations = []
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.db = None
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            self.db = sqlite3.connect(os.path.join(cache_dir, "desk_bars.sqlite"), check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS bars (chain TEXT, mint TEXT, pool TEXT, quote TEXT, interval TEXT,"
                            " t INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL, v_unit TEXT, source TEXT, observed REAL,"
                            " final INTEGER, kind TEXT, PRIMARY KEY (chain, mint, pool, quote, interval, t))")
            self._load()

    # ------------------------------------------------------------ interest (what the loop should keep fresh)
    def want(self, mint, pool, quote="usd", priority=2, interval="1m"):
        """Ask the loop to keep a series fresh. The highest priority wins; interests lapse unless renewed."""
        key = (CHAIN, mint, pool, quote, interval)
        now = self.clock()
        with self.lock:
            cur = self.interest.get(key)
            if not cur or priority <= cur[0] or now > cur[1]:
                self.interest[key] = (priority, now + INTEREST_TTL_S[priority])
            elif cur[0] == priority:
                self.interest[key] = (priority, now + INTEREST_TTL_S[priority])
            self._series(key).last_used = now
        return key

    def _series(self, key):
        s = self.series.get(key)
        if s is None:
            s = self.series[key] = Series(key)
            if len(self.series) > MAX_SERIES:          # drop the least recently used series that nobody wants
                live = {k for k, (p, exp) in self.interest.items() if exp > self.clock()}
                old = sorted((v.last_used, k) for k, v in self.series.items() if k not in live and k != key)
                for _, k in old[:len(self.series) - MAX_SERIES]:
                    del self.series[k]
        return s

    def active(self):
        """Live interests, highest priority first."""
        now = self.clock()
        with self.lock:
            return sorted(((p, k) for k, (p, exp) in self.interest.items() if exp > now), key=lambda x: (x[0], x[1]))

    # ------------------------------------------------------------ budget, Retry-After and back-off
    def _may_call(self, api):
        now = self.clock()
        with self.lock:
            self.calls[api] = [t for t in self.calls[api] if now - t < 60]
            if now < self.blocked[api] or len(self.calls[api]) >= self.budget[api]:
                return False
            self.calls[api].append(now)
            self.stats["calls_" + api] += 1
            return True

    def _failed(self, api, retry_after=None):
        now = self.clock()
        with self.lock:
            self.fails[api] += 1
            wait = retry_after if retry_after is not None else min(BACKOFF_S[1], BACKOFF_S[0] * 2 ** (self.fails[api] - 1))
            self.blocked[api] = max(self.blocked[api], now + wait)

    def _ok(self, api):
        with self.lock:
            self.fails[api] = 0

    def _call(self, api, url):
        """One request within budget. Returns JSON, or None when the budget/back-off says wait or it failed."""
        if not self._may_call(api):
            return None
        try:
            data = self.fetch(url, {"Accept": GT_ACCEPT} if api == "gt" else {"Accept": "application/json"})
        except RateLimited as e:
            self.stats["rate_limited"] += 1
            self._failed(api, e.retry_after)
            return None
        except Exception:                                  # noqa: BLE001  (network, HTTP 5xx, bad JSON)
            self.stats["failures"] += 1
            self._failed(api)
            return None
        self._ok(api)
        return data

    # ------------------------------------------------------------ the loop
    def due(self):
        """Series that need a fetch now, in priority order: (priority, key, limit, before)."""
        now, out = self.clock(), []
        for p, key in self.active():
            s = self.series.get(key) or self._series(key)
            if key[4] != "1m":
                continue                                    # 5m/15m are rolled from 1m here
            if not s.backfilled:
                out.append((p, key, 1000))
                continue
            every = REFRESH_S[p]
            if every is None:
                continue
            last_close = (max(s.bars) + s.sec) if s.bars else 0
            if now - s.last_fetch >= every and now >= last_close + 5:
                out.append((p, key, 5))
            elif any(b["kind"] == "provisional" for b in s.bars.values()) and now - s.last_fetch >= every:
                out.append((p, key, 5))
        return out

    def step(self):
        """Fetch what's due (as far as the budget allows) and the live prices. Returns the number of requests made."""
        made = 0
        for p, key, limit in self.due():
            if not self._fetch_bars(key, limit):
                break                                       # budget used up or backing off: try again next step
            made += 1
        if self._fetch_live():
            made += 1
        return made

    def start(self, every=1.0):
        if self._thread:
            return
        def run():
            while not self._stop.wait(every):
                try:
                    self.step()
                except Exception:                           # noqa: BLE001  (the loop never dies)
                    self.stats["failures"] += 1
        self._thread = threading.Thread(target=run, daemon=True, name="desk-feed")
        self._thread.start()

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------ GeckoTerminal bars
    def _fetch_bars(self, key, limit):
        chain, mint, pool, quote, interval = key
        s = self.series[key]
        url = (f"{GT}/networks/{chain}/pools/{pool}/ohlcv/minute?aggregate={INTERVALS[interval] // 60}&limit={limit}"
               f"&currency={'token' if quote == 'sol' else 'usd'}&token=base&include_empty_intervals=true")
        data = self._call("gt", url)
        now = self.clock()
        if data is None:
            return False
        s.last_fetch = now
        rows = ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        self.merge(key, rows, now, source="geckoterminal")
        s.backfilled = True
        s.last_ok = now
        return True

    def merge(self, key, rows, observed, source="geckoterminal"):
        """Add provider rows to a series: validate, classify, keep finals unless the provider revises them."""
        s = self._series(key)
        sec, unit = s.sec, "USD" if key[3] == "usd" else "quote (unverified)"
        clean = {}
        for r in rows if isinstance(rows, list) else []:
            b = check_bar(r, sec, observed)
            if b is None:
                self.stats["rejected"] += 1
                continue
            if b[0] in clean:
                self.stats["duplicates"] += 1
            clean[b[0]] = b
        prev_close = None
        for t in sorted(clean):
            t_, o, h, lo, c, v = clean[t]
            final = t + sec + FINAL_LAG_S <= observed
            empty = v == 0 and o == h == lo == c and (prev_close is None or abs(c - prev_close) <= abs(c) * 1e-9)
            kind = "provisional" if not final else "no_trade" if empty else "trade"
            bar = dict(t=t, o=o, h=h, l=lo, c=c, v=v, v_unit=unit, source=source, observed=observed, final=final, kind=kind)
            old = s.bars.get(t)
            if old and old["final"] and final and (old["c"], old["v"], old["h"], old["l"]) != (c, v, h, lo):
                self.stats["revised"] += 1
            if old and old["final"] and not final:
                continue                                    # never downgrade a final bar
            s.bars[t] = bar
            prev_close = c
        if len(s.bars) > MAX_BARS:
            for t in sorted(s.bars)[:len(s.bars) - MAX_BARS]:
                del s.bars[t]
        if s.bars:                                          # samples older than the newest provider bar are history now
            s.samples = [x for x in s.samples if x[0] >= max(s.bars) + sec]
        self._save(key, s)

    # ------------------------------------------------------------ DEX Screener live prices (one batched call)
    def _fetch_live(self, every=5):
        """One batched DEX Screener call (up to 30 pools) for the wanted series; samples only, never bars."""
        now = self.clock()
        if now - getattr(self, "_live_at", 0) < every:
            return False
        want = {}
        for p, key in self.active():
            if p <= 2:
                want.setdefault(key[2], []).append(key)
        if not want:
            return False
        pools = sorted(want)[:30]
        self._live_at = now
        data = self._call("ds", f"{DS}/latest/dex/pairs/{CHAIN}/{','.join(pools)}")
        if data is None:
            return False
        for pr in data.get("pairs") or []:
            pool = pr.get("pairAddress")
            for key in want.get(pool, []):
                quote_tok = ((pr.get("quoteToken") or {}).get("address"))
                px = _f(pr.get("priceUsd")) if key[3] == "usd" else _f(pr.get("priceNative")) if quote_tok in (WSOL, None) else None
                if px and px > 0:
                    self.sample(key, now, px)
                self.pools[pool] = dict(quote_token=quote_tok, dex=pr.get("dexId"), mint=(pr.get("baseToken") or {}).get("address"),
                                        liq_usd=_f((pr.get("liquidity") or {}).get("usd")), created=pr.get("pairCreatedAt"), seen=now)
        return True

    def sample(self, key, t, price):
        s = self._series(key)
        if s.samples and t < s.samples[-1][0]:
            return                                          # an older sample arriving late is ignored
        s.samples.append((t, price))
        s.samples = s.samples[-720:]

    # ------------------------------------------------------------ migrations (pump.fun curve -> AMM pool, etc.)
    def check_pools(self, mint, known_pool):
        """Ask DEX Screener for the token's pools. If its most liquid Solana pool is no longer the one we chart, record
        a migration (the old pool's history stays under the old pool)."""
        data = self._call("ds", f"{DS}/token-pairs/v1/{CHAIN}/{mint}")
        if not isinstance(data, list):
            return None
        pairs = [p for p in data if (p.get("baseToken") or {}).get("address") == mint and p.get("pairAddress")]
        if not pairs:
            return None
        best = max(pairs, key=lambda p: _f((p.get("liquidity") or {}).get("usd")) or 0)
        if best["pairAddress"] != known_pool:
            m = dict(mint=mint, from_pool=known_pool, to_pool=best["pairAddress"], dex=best.get("dexId"), t=self.clock())
            with self.lock:
                if not any(x["mint"] == mint and x["to_pool"] == m["to_pool"] for x in self.migrations):
                    self.migrations.append(m)
                    self.stats["migrations"] += 1
            return m
        return None

    # ------------------------------------------------------------ reading (pages, replay)
    def rolled(self, s1, interval):
        """5m/15m bars built from complete windows of final 1m bars (trade or no_trade)."""
        sec, out = INTERVALS[interval], []
        by = {}
        for b in s1.ordered():
            by.setdefault(b["t"] // sec * sec, []).append(b)
        for t in sorted(by):
            bs = by[t]
            if len(bs) != sec // 60 or not all(b["final"] for b in bs):
                continue
            out.append(dict(t=t, o=bs[0]["o"], h=max(b["h"] for b in bs), l=min(b["l"] for b in bs), c=bs[-1]["c"],
                            v=sum(b["v"] for b in bs), v_unit=bs[0]["v_unit"], source="local roll-up of 1m",
                            observed=max(b["observed"] for b in bs), final=True,
                            kind="no_trade" if all(b["kind"] == "no_trade" for b in bs) else "rolled"))
        return out

    def compare(self, rolled, provider):
        """Largest relative close / volume differences between local roll-ups and provider bars at the same time."""
        p = {b["t"]: b for b in provider if b["final"]}
        dc = dv = 0.0
        n = 0
        for b in rolled:
            q = p.get(b["t"])
            if not q:
                continue
            n += 1
            dc = max(dc, abs(b["c"] / q["c"] - 1))
            if q["v"] or b["v"]:
                dv = max(dv, abs(b["v"] - q["v"]) / max(q["v"], b["v"]))
        self.stats["rolled_checked"] += n
        self.stats["rolled_diff_max"] = max(self.stats["rolled_diff_max"], dc)
        return dict(matched=n, close_diff_max=dc, volume_diff_max=dv)

    def view(self, mint, pool, quote="usd", interval="1m", priority=0):
        """What a page shows: bars (with kinds), the sampled overlay for the open interval, gaps and freshness.
        Registers interest (so the loop keeps it fresh); never fetches by itself."""
        k1 = self.want(mint, pool, quote, priority, "1m")
        now = self.clock()
        with self.lock:
            self.stats["reads"] += 1
            s1 = self.series[k1]
            bars = s1.ordered() if interval == "1m" else self.rolled(s1, interval)
            if bars:
                self.stats["read_hits"] += 1
            else:
                self.stats["read_misses"] += 1
            sec = INTERVALS[interval]
            open_t = now // sec * sec
            smp = [p for t, p in s1.samples if t >= open_t]
            last = s1.ordered()[-1] if s1.bars else None
            sampled = dict(t=int(open_t), o=smp[0], h=max(smp), l=min(smp), c=smp[-1], n=len(smp), kind="sampled",
                           source="dexscreener price samples") if smp else None
            lag = (now - (last["t"] + 60)) if last else None
            return dict(key=dict(chain=k1[0], mint=mint, pool=pool, quote=quote, interval=interval),
                        bars=[[b["t"], b["o"], b["h"], b["l"], b["c"], b["v"], b["kind"]] for b in bars],
                        v_unit=bars[0]["v_unit"] if bars else ("USD" if quote == "usd" else "quote (unverified)"),
                        sampled=sampled, gaps=s1.gaps() if interval == "1m" else [], backfilled=s1.backfilled,
                        last_fetch=s1.last_fetch, lag_s=lag, stale=bool(s1.last_ok) and now - s1.last_ok > 3 * 60,
                        source="geckoterminal" + (" (rolled here)" if interval != "1m" else ""),
                        migration=next((m for m in self.migrations if m["from_pool"] == pool), None))

    def replay(self, mint, pool, quote, interval, asof):
        """Bars as they could have been known at `asof`: only bars closed by then, no provisional or sampled ones."""
        k1 = (CHAIN, mint, pool, quote, "1m")
        with self.lock:
            s1 = self.series.get(k1)
            if not s1:
                return []
            bars = s1.ordered() if interval == "1m" else self.rolled(s1, interval)
        sec = INTERVALS[interval]
        return [b for b in bars if b["t"] + sec <= asof and b["kind"] != "provisional"]

    def health(self):
        now = self.clock()
        with self.lock:
            per_min = {a: len([t for t in self.calls[a] if now - t < 60]) for a in self.calls}
            return dict(stats=dict(self.stats), series=len(self.series), interests=len(self.active()),
                        calls_last_min=per_min, blocked_s={a: max(0, round(self.blocked[a] - now)) for a in self.blocked},
                        budget=self.budget, migrations=list(self.migrations[-10:]))

    # ------------------------------------------------------------ optional on-disk cache (desk bars only)
    def _save(self, key, s):
        if not self.db:
            return
        rows = [(*key, b["t"], b["o"], b["h"], b["l"], b["c"], b["v"], b["v_unit"], b["source"], b["observed"],
                 int(b["final"]), b["kind"]) for b in s.bars.values() if b["final"]]
        with self.lock:
            self.db.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            if s.bars:                                       # keep the file bounded too
                self.db.execute("DELETE FROM bars WHERE chain=? AND mint=? AND pool=? AND quote=? AND interval=? AND t<?",
                                (*key, sorted(s.bars)[0]))
            self.db.commit()

    def _load(self):
        for r in self.db.execute("SELECT * FROM bars ORDER BY t"):
            key = tuple(r[:5])
            if key[4] not in INTERVALS:
                continue
            s = self._series(key)
            s.bars[r[5]] = dict(t=r[5], o=r[6], h=r[7], l=r[8], c=r[9], v=r[10], v_unit=r[11], source=r[12], observed=r[13],
                                final=bool(r[14]), kind=r[15])
        for s in self.series.values():                      # archived history: refresh only recent bars when wanted
            s.backfilled = bool(s.bars)
