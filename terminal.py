"""
terminal.py - crypto trading terminal for BTC, ETH, SOL and ZEC: live candles, multi-exchange order book walls,
liquidity heatmap, RSI, open interest and futures volume in one window (pick the coin top-left), plus two paper
trading bots that trade all four coins from one account each.

Usage:
    Keep this file in the same folder as fetch_candles.py, record_orderbook.py and open_interest.py,
    then double-click it (or run:  python terminal.py). Your browser opens the terminal automatically.

    python terminal.py --exchange coinbase --symbol BTC/USD

While it runs it also keeps recording: candles go to data/*.parquet, order book snapshots to
data/orderbook/. Leave the black window open; close it (or Ctrl+C) to stop.
"""

import argparse
import json
import socket
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fetch_candles as fc          # candle download/save logic (also installs libraries if missing)
    import record_orderbook as rob      # order book bucketing, walls, and hourly storage
    import open_interest as oi          # open interest from Coinalyze
    import strategy as strat            # shared engine: candles, RSI, sizing, fees, paper account
    import strategy_vwap as strat_vwap  # VWAP Reversion's rules
    import project as proj              # Project's rules (reaction reversals + trend continuation)
    import rsi_timing as rtime          # Project's learned RSI-timing requirement + range mode
    import project_clones as clones     # test copies of Project, each with one extra rule (+ the Learned Filter)
    import journal                      # the Trade Journal page (/journal)
    import coins as C                   # the coin list + per-coin settings (bucket size, decimals, wall sizes)
    import data_check as dchk           # interval check of the data the bots use (no extra requests)
    from safe_io import atomic_replace, quarantine   # saves that retry while Windows has a file open; damaged files set aside
    import backup_data as bk            # daily backup of data/ to backups/ and OneDrive
    import trade_memory as tmem         # each setup's numbers + what skipped setups would have done (Patterns tab)
    import trade_brain as tbrain        # each bot's brain (not Project's): uses that memory for entries and exits
    import phone                        # the view-only phone page + which addresses it may answer
except ImportError as e:
    raise SystemExit(f"Missing file: {e.name}.py - keep terminal.py in the same folder as "
                     "fetch_candles.py, record_orderbook.py, open_interest.py, strategy.py, strategy_vwap.py, project.py, project_clones.py, rsi_timing.py, "
                     "journal.py, coins.py, data_check.py, backup_data.py, trade_memory.py, trade_brain.py and phone.py.")

import ccxt
import numpy as np
import pandas as pd

STATE = {"status": "starting", "wall": 3.0}
# everything per coin: candles, latest order book per exchange, history stores, exchange names, main price source
COIN = {c: {"candles": {}, "books": {}, "stores": {}, "names": {}, "primary": None, "loading": "waiting to start",
            "viewed": 0.0,          # last time the browser asked for this coin (the coin on screen refreshes fastest)
            "fresh_at": 0,          # ms: when the candles were last refreshed from the exchange
            "full_at": 0,           # ms: when finished candles were last saved
            "candle_err": None,
            "counts": {}}           # candles available per timeframe (so the page can explain an empty chart)
        for c in C.ORDER}
LOCK = threading.Lock()


def fmt_clock(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%I:%M %p").lstrip("0")


def coin_arg(q):
    """?coin=ETH -> 'ETH' (anything unknown falls back to BTC)."""
    c = (q.get("coin", ["BTC"])[0] or "BTC").upper()
    return c if c in COIN else "BTC"

# Main trading sessions in UTC hours (approximate, ignores daylight saving shifts).
SESSIONS = [("Asia", 0, 8), ("London", 7, 16), ("New York", 13, 21)]


def active_sessions(now_utc: datetime):
    h = now_utc.hour + now_utc.minute / 60
    return [name for name, start, end in SESSIONS if start <= h < end] or ["Off-hours"]


def session_levels(df, now):
    """High/low of the latest Asia, London and New York sessions (current one if it's running), from 1m candles."""
    if df is None or df.empty:
        return []
    out = []
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for name, start, end in SESSIONS:
        s = midnight + timedelta(hours=start)
        if s > now:
            s -= timedelta(days=1)
        e = s + timedelta(hours=end - start)
        sm, em = int(s.timestamp() * 1000), int(min(e, now).timestamp() * 1000)
        w = df[(df["timestamp"] >= sm) & (df["timestamp"] < em)]
        if not w.empty:
            hi, lo = w.loc[w["high"].idxmax()], w.loc[w["low"].idxmin()]
            out.append(dict(name=name, high=float(hi["high"]), low=float(lo["low"]), active=now < e,
                            high_t=int(hi["timestamp"]), low_t=int(lo["timestamp"]),
                            start=sm, end=int(w["timestamp"].max())))
    return out


def new_exchange(name):
    ex = fc.pace(getattr(ccxt, name)({"enableRateLimit": True}))   # all connections to one exchange share a pace
    ex.load_markets()
    return ex


# ---------------- background workers ----------------

LIVE_VIEWED_S = 2      # the coin on screen: forming candle refreshed every 2s
LIVE_OTHER_S = 15      # coins not on screen (bots only use finished candles, so these just keep the coin menu fresh)


def candle_worker(ex, coin, days):
    """One per coin. Finished candles are saved 4s after every minute closes (so the bots judge a candle seconds
    after it closes, not up to a minute later). The forming candle is refreshed every 2s for the coin on screen
    and every 15s for the others. History downloads in the background, so the terminal opens right away."""
    symbol = C.COINS[coin]["symbol"]
    frames, next_full, last_live, fails = None, 0.0, 0.0, 0
    while True:
        now = time.time()
        try:
            force = False
            if frames is None or now >= next_full:
                if frames is None:
                    with LOCK:
                        COIN[coin]["loading"] = f"downloading {coin} candle history (first run can take a few minutes)"
                frames = fc.refresh_all(ex, symbol, days, quiet=True)
                next_full = (time.time() // 60 + 1) * 60 + 4          # 4s after the next minute closes
                force = True
                with LOCK:
                    COIN[coin]["full_at"] = int(time.time() * 1000)
            with LOCK:
                viewed = time.time() - COIN[coin]["viewed"] < 30
            if force or time.time() - last_live >= (LIVE_VIEWED_S if viewed else LIVE_OTHER_S):
                shown = fc.with_live_candle(ex, symbol, frames)
                last_live = time.time()
                have = {tf: (0 if df is None else len(df)) for tf, df in shown.items()}
                with LOCK:
                    COIN[coin]["candles"] = shown
                    COIN[coin]["counts"] = have
                    # only "ready" once there is something to draw - otherwise say so plainly
                    COIN[coin]["loading"] = None if have.get("1m", 0) >= 2 else \
                        f"{coin} can't be viewed yet - {ex.id} hasn't sent any {coin} candles"
                    COIN[coin]["fresh_at"] = int(last_live * 1000)
                    COIN[coin]["candle_err"] = None
            fails = 0
        except (ccxt.NetworkError, ccxt.ExchangeError) as e:
            fails += 1
            if isinstance(e, ccxt.RateLimitExceeded):
                fc.cool_down(ex, 5, f" ({coin} candles)")
            with LOCK:
                COIN[coin]["candle_err"] = f"{type(e).__name__} - retrying"
            if not isinstance(e, ccxt.RateLimitExceeded) and (fails in (1, 10) or fails % 60 == 0):
                print(f"{time.strftime('%I:%M:%S %p')}  {coin} candles: hiccup ({type(e).__name__}), retrying")
            time.sleep(min(30, 2 * fails))
        except Exception as e:
            traceback.print_exc()
            with LOCK:
                COIN[coin]["candle_err"] = f"{coin} candles failed ({type(e).__name__}) - retrying"
            time.sleep(5)
        time.sleep(0.5)


# Order books from several exchanges. Each exchange+coin is recorded to its own folder (so history stays
# per-exchange for backtests), and the live view + heatmap add the exchanges together.
POLL_SECONDS = {"bitstamp": 6}           # Bitstamp sends its whole book each time, so ask less often
SHORT_NAMES = {"coinbase": "Coinbase", "coinbaseexchange": "Coinbase", "kraken": "Kraken",
               "bitstamp": "Bitstamp", "gemini": "Gemini"}


def book_worker(ex, coins, args):
    """One per exchange: reads the order book of every coin that exchange lists - BTC every 2s, others every 3s,
    stretched automatically if that would exceed the exchange's request limit (Kraken allows ~1 per second).
    Every read updates the live price/ladder (and exits); snapshots are SAVED every 5s (BTC) / 10s (others)."""
    stores, due, last_flush, last_saved, fails = {}, {}, {}, {}, 0
    spacing = max(0.05, (getattr(ex, "rateLimit", 100) or 100) / 1000 * 1.15)   # seconds between requests, with margin
    poll = {c: max(C.COINS[c]["book_poll"], POLL_SECONDS.get(ex.id, 0)) for c in coins}
    stretch = max(1.0, spacing * sum(1 / v for v in poll.values()))
    poll = {c: v * stretch for c, v in poll.items()}
    if stretch > 1.01:
        print(f"  {SHORT_NAMES.get(ex.id, ex.name)}: order books every " + ", ".join(f"{c} {v:.1f}s" for c, v in poll.items()) +
              " (its request limit)")
    for coin in coins:
        safe = C.COINS[coin]["symbol"].replace("/", "-").replace(":", "_")
        stores[coin] = rob.HourlyStore(HERE / "data" / "orderbook" / f"{ex.id}_{safe}")
        with LOCK:
            COIN[coin]["stores"][ex.id] = stores[coin]
            COIN[coin]["names"][ex.id] = SHORT_NAMES.get(ex.id, ex.name)
        ensure_rollups(stores[coin])               # summarize any finished hours from earlier runs
    while True:
        now = time.time()
        for coin in coins:
            if now < due.get(coin, 0):
                continue
            due[coin] = now + poll[coin]
            store = stores[coin]
            try:
                book = rob.fetch_book(ex, C.COINS[coin]["symbol"], args.depth)
                bids, asks = book.get("bids") or [], book.get("asks") or []
                if not bids or not asks:
                    continue
                size = C.bucket(coin, (bids[0][0] + asks[0][0]) / 2)
                mid, reach, rows = rob.bucketize(book, args.band, size)
                if rows:
                    ts = ex.milliseconds()
                    keep = ts - last_saved.get(coin, 0) >= max(C.COINS[coin]["book_every"], args.every if coin == "BTC" else 0) * 1000 - 300
                    prev_hour = store.hour
                    # a new hour: save the finished hour's file and open the new one BEFORE taking the lock, so the
                    # page and the bots never wait for the disk (only this thread writes to the store)
                    new_hour = store.roll_load(ts) if keep and store.needs_roll(ts) else None
                    with LOCK:
                        if new_hour:
                            store.install(*new_hour)
                        if keep:
                            store.add(ts, mid, rows)              # memory only now - the hour already matches
                        COIN[coin]["books"][ex.id] = dict(mid=mid, rows=rows, ts=ts)
                    if keep:
                        last_saved[coin] = ts
                    if prev_hour and store.hour != prev_hour:    # an hour just finished -> summarize it
                        ensure_rollups(store)
                fails = 0
                if time.time() - last_flush.get(coin, 0) >= 60:
                    last_flush[coin] = time.time()
                    store.flush()
                    if coin == "BTC" and ex.id == COIN["BTC"]["primary"]:
                        agg = aggregate_book("BTC")
                        if agg:
                            desc = ", ".join(f"{w['side']} ${w['price']:,.0f} ({w['size']:.1f})"
                                             for w in sorted(agg["walls"], key=lambda w: -w["price"])) or "none"
                            print(f"{time.strftime('%I:%M:%S %p')}  BTC ${agg['mid']:,.2f}  "
                                  f"[{'+'.join(agg['live_names'])}]  walls: {desc}")
            except (ccxt.NetworkError, ccxt.ExchangeError) as e:
                fails += 1
                if isinstance(e, ccxt.RateLimitExceeded):
                    fc.cool_down(ex, 5, f" ({coin} order book)")
                elif fails in (1, 10) or fails % 60 == 0:
                    print(f"{time.strftime('%I:%M:%S %p')}  {ex.name} {coin} order book: hiccup ({type(e).__name__}), retrying")
            except Exception:
                traceback.print_exc()
        time.sleep(max(0.2, min(due.values(), default=time.time() + 1) - time.time()))


def parse_ex(q):
    """?ex=coinbase,kraken -> {"coinbase", "kraken"}; missing/empty -> None (= all exchanges)."""
    raw = q.get("ex", [""])[0]
    picked = {e for e in raw.split(",") if e}
    return frozenset(picked) if picked else None


def aggregate_book(coin="BTC", ex_filter=None, max_age_ms=30_000):
    """Add up the latest order book from every (selected) exchange that reported recently."""
    with LOCK:
        all_books = dict(COIN[coin]["books"])
        names = dict(COIN[coin]["names"])
        primary = COIN[coin]["primary"]
    books = {k: v for k, v in all_books.items() if ex_filter is None or k in ex_filter}
    now = int(time.time() * 1000)
    live = {k: v for k, v in books.items() if now - v["ts"] <= max_age_ms}
    if not live:
        return None
    prim = all_books.get(primary)
    if prim and now - prim["ts"] <= max_age_ms:      # price always comes from the main exchange
        mid = prim["mid"]
    else:
        mid = sum(b["mid"] for b in live.values()) / len(live)
    sums, parts = {}, {}
    for exid, bk in live.items():
        for side, price, size in bk["rows"]:
            key = (side, price)
            sums[key] = sums.get(key, 0.0) + size
            parts.setdefault(key, {})[names.get(exid, exid)] = round(size, 4)
    rows = [(side, price, size) for (side, price), size in sums.items()]
    walls = rob.find_walls(rows, mid, STATE.get("wall", 3.0), top=4)
    return dict(mid=mid, rows=rows, parts=parts, walls=walls, ts=max(b["ts"] for b in live.values()),
                live_names=[names.get(k, k) for k in live])


def book_mid(coin="BTC", max_age_ms=30_000):
    """The mid price aggregate_book() would report, without adding up every price level (much cheaper)."""
    with LOCK:
        books = {k: (v["ts"], v["mid"]) for k, v in COIN[coin]["books"].items()}
        primary = COIN[coin]["primary"]
    now = int(time.time() * 1000)
    live = {k: m for k, (ts, m) in books.items() if now - ts <= max_age_ms}
    if not live:
        return None
    return live[primary] if primary in live else sum(live.values()) / len(live)


def exchange_list(coin="BTC"):
    with LOCK:
        books, names, stores = dict(COIN[coin]["books"]), dict(COIN[coin]["names"]), dict(COIN[coin]["stores"])
    now = int(time.time() * 1000)
    return [dict(id=k, name=names.get(k, k), live=k in books and now - books[k]["ts"] <= 30_000) for k in stores]


# ---- heatmap over different time ranges ----
# Raw snapshots (every 5s) are big, so each finished hour is also saved as 5-minute averages
# ("rollups"). Long views (1 week, 1 month) are built from those and stay fast.
FIVE_MIN = 5 * 60 * 1000
RANGES = {   # name: (span, time bin = candle size, price step in buckets, recompute every N seconds, candle timeframe)
    "2h": (2 * 3600_000, 120_000, 1, 15, None),           # 2-minute candles built from order book mid price
    "1d": (86_400_000, 900_000, 1, 120, "15m"),
    "1w": (7 * 86_400_000, 3_600_000, 2, 300, "1h"),
    "1m": (30 * 86_400_000, 14_400_000, 4, 300, "4h"),
}                                # price step = buckets x the coin's bucket size ($25, $50, $100 on BTC)
HEAT_CACHE, HEAT_LOCK = {}, threading.Lock()


def avg_bins(raw, bin_ms):
    """Raw snapshots -> average BTC resting at each price in each time bin (both sides combined)."""
    if raw.empty:
        return pd.DataFrame(columns=["t", "price", "size", "mid"])
    r = raw.assign(t=raw["ts"] // bin_ms * bin_ms)
    snaps = r.groupby("t")["ts"].nunique().rename("n")
    out = r.groupby(["t", "price"], observed=True)["size"].sum().reset_index().join(snaps, on="t")
    out["size"] = out["size"] / out["n"]
    mids = r.groupby("t")["mid"].mean().rename("mid")
    return out.drop(columns="n").join(mids, on="t")


def coarsen(df, bin_ms, step):
    """Merge fine bins into bigger time bins (averaging) and bigger price steps (summing)."""
    d = df.assign(T=df["t"] // bin_ms * bin_ms)
    if step:
        d["price"] = (d["price"] // step * step).round(8)
    nbins = d.groupby("T")["t"].nunique().rename("n")
    out = d.groupby(["T", "price"])["size"].sum().reset_index().join(nbins, on="T")
    out["size"] = out["size"] / out["n"]
    mids = d.groupby("T")["mid"].mean()
    return out.rename(columns={"T": "t"}).drop(columns="n"), mids


def rollup_dir(store):
    return store.folder.parent / (store.folder.name + "_5m")


def _read_book_file(f, rollup=False):
    """Read one finished order-book file. A damaged one (cut short by a crash or power cut) no longer breaks the
    heatmap / levels on every refresh: a 5m summary is deleted (it gets rebuilt from the hour's file), a damaged
    hour file is set aside in data/damaged. Returns None for a file that couldn't be read."""
    try:
        return pd.read_parquet(f)
    except Exception:
        if rollup:
            try:
                f.unlink()
                print(f"{time.strftime('%I:%M:%S %p')}  {f.parent.name}/{f.name} summary was damaged - rebuilding it")
            except OSError:
                pass
        else:
            quarantine(f, HERE / "data")
        return None


def ensure_rollups(store):
    out = rollup_dir(store)
    out.mkdir(parents=True, exist_ok=True)
    for f in sorted(store.folder.glob("*.parquet")):
        if f.stem == store.hour or (out / f.name).exists():
            continue
        raw = _read_book_file(f)
        if raw is None:
            continue
        try:
            # its own temporary file, then swapped in whole: a crash (or the page and the recorder summarizing the
            # same hour at once) can never leave a half-written summary behind
            tmp = out / f"{f.stem}.{threading.get_ident()}.tmp"
            avg_bins(raw, FIVE_MIN).to_parquet(tmp, index=False)
            atomic_replace(tmp, out / f.name)
        except Exception as e:
            print(f"    (couldn't summarize {f.name}: {e})")


def current_hour_raw(store):
    with LOCK:
        return store.rows.frame()          # compact columns -> a copy as a table (same values as before)


def recent_raw(store, cutoff, hours):
    files = sorted(store.folder.glob("*.parquet"))[-(hours + 2):]
    frames = [_read_book_file(f) for f in files if f.stem != store.hour]
    raw = pd.concat([x for x in frames if x is not None] + [current_hour_raw(store)], ignore_index=True)
    return raw[raw["ts"] >= cutoff]


def rollups_since(store, cutoff):
    ensure_rollups(store)
    first_hour = datetime.fromtimestamp(cutoff / 1000, tz=timezone.utc).strftime("%Y-%m-%d_%H")
    parts = [_read_book_file(f, rollup=True) for f in sorted(rollup_dir(store).glob("*.parquet")) if f.stem >= first_hour]
    parts = [x for x in parts if x is not None]
    parts.append(avg_bins(current_hour_raw(store), FIVE_MIN))
    parts = [p for p in parts if not p.empty]
    if not parts:
        return pd.DataFrame(columns=["t", "price", "size", "mid"])
    fine = pd.concat(parts, ignore_index=True)
    return fine[fine["t"] >= cutoff]


def all_stores(coin="BTC", ex_filter=None):
    with LOCK:
        return {k: v for k, v in COIN[coin]["stores"].items() if ex_filter is None or k in ex_filter}


def load_fine_all(coin, span, raw_bin_ms, ex_filter=None):
    """Every (selected) exchange's book history for the last `span` ms, time-binned, stacked together."""
    cutoff = int(time.time() * 1000) - span
    parts = []
    for exid, store in all_stores(coin, ex_filter).items():
        if span <= 4 * 3600_000:
            f = avg_bins(recent_raw(store, cutoff, int(span // 3600_000) + 1), raw_bin_ms)
        else:
            f = rollups_since(store, cutoff)
        if not f.empty:
            parts.append(f.assign(ex=exid))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["t", "price", "size", "mid", "ex"])


def compute_heat(coin, rng, ex_filter=None):
    span, bin_ms, nb, _, _ = RANGES[rng]
    step = nb * (C.bucket(coin) or 1.0)
    cutoff = int(time.time() * 1000) - span
    stores = all_stores(coin, ex_filter)
    every_store = all_stores(coin)
    primary = COIN[coin]["primary"]
    candles = None
    fine = load_fine_all(coin, span, bin_ms if rng == "2h" else FIVE_MIN, ex_filter)
    if rng == "2h" and primary in every_store:     # 2-minute candles from the main exchange's mid price
        snaps = recent_raw(every_store[primary], cutoff, 2).drop_duplicates("ts").sort_values("ts")
        if not snaps.empty:
            g = snaps.groupby(snaps["ts"] // bin_ms * bin_ms)["mid"]
            ohlc = pd.DataFrame({"o": g.first(), "h": g.max(), "l": g.min(), "c": g.last()})
            candles = [[int(t), *map(float, r)] for t, r in zip(ohlc.index, ohlc.values)]
    if fine.empty:
        return None
    grid, _ = coarsen(fine, bin_ms, step)
    heat = grid.pivot_table(index="price", columns="t", values="size", fill_value=0)
    # put every time slot on the grid; slots with no recording (terminal was off) stay empty, not smeared
    full = range(int(heat.columns.min()), int(heat.columns.max()) + bin_ms, bin_ms)
    heat = heat.reindex(columns=full)
    z = [[None if v != v else round(float(v), 3) for v in row] for row in heat.values]
    firsts = [sorted(st.folder.glob("*.parquet"))[0].stem for st in stores.values() if any(st.folder.glob("*.parquet"))]
    since = min(firsts) if firsts else datetime.now(timezone.utc).strftime("%Y-%m-%d_%H")
    since_ms = int(datetime.strptime(since, "%Y-%m-%d_%H").replace(tzinfo=timezone.utc).timestamp() * 1000)
    return dict(range=rng, t=[int(x) for x in heat.columns],
                price=[float(p) + step / 2 for p in heat.index],      # center of each price bucket
                z=z, since=since_ms, span=span, step=step, candles=candles,
                exchanges=[COIN[coin]["names"].get(e, e) for e in sorted(set(fine["ex"]))])


LEVEL_RANGES = {   # name: (span, price step in buckets, recompute every N seconds)
    "1h": (3600_000, 1, 60), "4h": (4 * 3600_000, 1, 60),
    "1d": (86_400_000, 2, 300), "1w": (7 * 86_400_000, 4, 300),
}
LEVEL_CACHE = {}


def compute_levels(coin, rng, mid, ex_filter=None, top=4):
    """Price levels where the most coins sat on average over the window (the levels that kept getting defended)."""
    span, nb, _ = LEVEL_RANGES[rng]
    step = nb * (C.bucket(coin) or 1.0)
    fine = load_fine_all(coin, span, 60_000, ex_filter)
    if fine.empty:
        return None
    f = fine.assign(price=(fine["price"] // step * step).round(8))
    per_bin = f.groupby(["t", "price"])["size"].sum().reset_index()      # all exchanges added together
    nbins = per_bin["t"].nunique()
    avg = per_bin.groupby("price")["size"].sum() / nbins          # average BTC resting at each level
    typical = float(avg.median()) or 1.0
    avg = avg[(avg.index >= mid * 0.95) & (avg.index <= mid * 1.05)]
    bids = avg[avg.index + step <= mid].nlargest(top)
    asks = avg[avg.index >= mid].nlargest(top)
    levels = [dict(side="bid", price=float(p), size=float(z), x_typical=float(z) / typical) for p, z in bids.items()]
    levels += [dict(side="ask", price=float(p), size=float(z), x_typical=float(z) / typical) for p, z in asks.items()]
    covered = (int(f["t"].max()) - int(f["t"].min())) if nbins > 1 else 0
    return dict(range=rng, step=step, levels=levels, covered=covered, span=span)


def get_levels(coin, rng, ex_filter=None):
    book = aggregate_book(coin, ex_filter)
    if rng not in LEVEL_RANGES or not book:
        return None
    key = (coin, rng, ex_filter)
    with HEAT_LOCK:
        hit = LEVEL_CACHE.get(key)
        if hit and time.time() - hit[0] < LEVEL_RANGES[rng][2]:
            return hit[1]
        res = compute_levels(coin, rng, book["mid"], ex_filter)
        LEVEL_CACHE[key] = (time.time(), res)
        return res


def get_heat(coin, rng, ex_filter=None):
    if rng not in RANGES:
        rng = "2h"
    if not all_stores(coin, ex_filter):
        return None
    key = (coin, rng, ex_filter)
    with HEAT_LOCK:                      # one computation at a time; reuse recent results
        hit = HEAT_CACHE.get(key)
        if hit and time.time() - hit[0] < RANGES[rng][3]:
            heat = hit[1]
        else:
            heat = compute_heat(coin, rng, ex_filter)
            HEAT_CACHE[key] = (time.time(), heat)
    tf = RANGES[rng][4]
    if heat and tf:                          # candles are attached fresh, so the newest one stays live
        with LOCK:
            df = COIN[coin]["candles"].get(tf)
        if df is not None:
            recent = df[df["timestamp"] >= heat["t"][0]]
            heat = dict(heat, candles=recent[["timestamp", "open", "high", "low", "close"]].values.tolist())
    return heat


# ---------------- paper trading bot ----------------
# Runs the same rules as backtest.py on live data, with a fake $10,000 account saved to data/paper/account.json.

def safe_json(obj):
    """json.dumps that never writes Infinity/NaN (browsers reject them - e.g. profit factor is infinite until the
    first losing trade, which used to freeze the bot panel)."""
    def clean(o):
        if isinstance(o, float):
            return o if o == o and abs(o) != float("inf") else (1e12 if o == float("inf") else -1e12 if o == float("-inf") else None)
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, np.generic):
            return clean(o.item())
        return o
    return json.dumps(clean(obj))


class PaperBot:
    """One paper account that trades every coin. Each coin keeps its own memory (watches, learned RSI timing,
    checklist, last candle judged); the account (equity, open trades, limits) is shared."""
    M5 = 300_000
    TIMING_SHARED = {}                                    # coin -> (key, RsiTiming) shared by bots with the same settings
    SHARED_CTX = {}                                       # coin -> (key, project.Context): candles + indicators worked
    SHARED_LOCK = threading.Lock()                        # out once per 5m candle for Project and all its copies
    GAP_MS = 30_000                                       # no step for this long (PC asleep, frozen) = a gap to replay

    def __init__(self, key, name, rules, cfg, setups, filename, needs_futures, timing_cfg=None, brain=False):
        self.key, self.name, self.rules, self.cfg, self.setups = key, name, rules, cfg, setups
        self.timing_cfg = timing_cfg
        mem = getattr(rules, "USES_MEMORY", False)
        self.per = {c: dict(armed={} if mem else [], timing=None, timing_key=None, gate=None, checklist=None,
                            last_eval=0, status="starting", drawings=None) for c in C.ORDER}
        self.FILE = HERE / "data" / "paper" / filename
        self.ARCHIVE = self.FILE.with_name(self.FILE.stem + "_archive.jsonl")   # closed trades beyond the newest KEEP
        self.archived = 0                                 # how many of book.closed (the oldest) are in the archive file
        self.needs_futures = needs_futures
        self.lock = threading.Lock()
        self.enabled = True
        self.signals, self.status = [], "starting"
        self.events = []                                  # activity log: entries, exits, skips (shown in the bot panel)
        self.book = strat.Book(10_000.0, cfg, setups)
        self.rules_ver = journal.rules_fingerprint(cfg)   # changes whenever a number in this bot's settings changes
        self.versions = {}                                # settings version -> when it was first used
        self.funnel = self.new_funnel()                   # what happened to every setup it found (dashboard "Signals")
        self._last_step, self.gap = None, None            # sleep/hibernate catch-up (see catch_up)
        try:
            d = self._read_account()
            self.book.equity, self.book.start = d["equity"], d["start"]
            self.book.open, self.book.closed = d["open"], d["closed"]
            self.enabled, self.signals = d.get("enabled", True), d.get("signals", [])
            self.events = d.get("events", [])
            self.versions = d.get("versions", {})
            self.funnel = d.get("funnel") or self.funnel
            self.archived = d.get("archived", 0)
            if self.archived:                             # older closed trades live in the archive file
                self.book.closed = self._read_archive() + self.book.closed
            le = d.get("last_eval", 0)
            for c, v in (le.items() if isinstance(le, dict) else [("BTC", le)]):   # older files: one number (BTC)
                if c in self.per:
                    self.per[c]["last_eval"] = v
        except FileNotFoundError:
            pass
        except Exception as e:
            # never let the fresh account overwrite the old file: keep it aside in data/damaged so nothing is lost
            kept = quarantine(self.FILE, HERE / "data") if self.FILE.exists() else None
            print(f"  {name}: couldn't read saved account ({e}) - starting a fresh one"
                  + (f"; the old file was kept in {kept}" if kept else ""))
        self.versions.setdefault(self.rules_ver, int(time.time() * 1000))
        self.memory = tmem.SetupMemory(self.FILE, cfg)    # every setup's plain outcome, taken or not ("shadow trades")
        bpath = self.FILE.with_name(self.FILE.stem + "_brain.json")   # the brain's diary of what it learned
        self.brain = (tbrain.LearnedFilter(self.memory, cfg, path=bpath) if brain == "learned" else
                      tbrain.Brain(self.memory, cfg, path=bpath) if brain else None)   # Project has none: it's the control group
        self.waiting = []                                 # Learned Filter: entries waiting for a better price
        self.decisions = tmem.DecisionLog(self.FILE, cfg) # every stop/target move, early exit and close "hold" call

    KEEP = 500                                            # closed trades kept in the account file; older ones -> archive

    @staticmethod
    def new_funnel():
        return dict(since=int(time.time() * 1000), coins={})

    def count(self, coin, what, kind=None):
        """Tally for the dashboard's Signals tab: found / taken / missed, or a skip reason."""
        f = self.funnel.setdefault("coins", {}).setdefault(coin, dict(found=0, taken=0, missed=0, skips={}))
        if kind:
            f["skips"][kind] = f["skips"].get(kind, 0) + 1
        else:
            f[what] = f.get(what, 0) + 1

    def _read_account(self):
        """The saved account. If the file can't be read but a finished temporary copy from the last save is there
        (the PC stopped between writing it and swapping it in), use that."""
        try:
            return json.loads(self.FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise
        except Exception:
            tmp = self.FILE.with_suffix(".tmp")
            try:
                d = json.loads(tmp.read_text(encoding="utf-8"))
            except Exception:
                raise ValueError(f"{self.FILE.name} is damaged") from None
            print(f"  {self.name}: {self.FILE.name} was damaged - using the copy from its last save")
            return d

    def _archive_lines(self):
        try:
            return self.ARCHIVE.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []

    def _read_archive(self):
        """The first `archived` trades of the archive. A half-written line (the PC stopped mid-save) is skipped
        rather than losing the whole account."""
        out = []
        for x in self._archive_lines()[:self.archived]:
            try:
                out.append(json.loads(x))
            except ValueError:
                pass
        self.archived = len(out)
        return out

    def save(self):
        self.FILE.parent.mkdir(parents=True, exist_ok=True)
        closed = self.book.closed
        cut = max(0, len(closed) - self.KEEP)
        if cut > self.archived:                           # append to the archive FIRST: a crash then only leaves extra lines,
            lines = self._archive_lines()                 # which loading ignores (it reads `archived` lines)...
            if len(lines) != self.archived:               # ...but trim them before adding more, or the next load would
                tmp = self.ARCHIVE.with_suffix(".tmp")    # read those leftovers in place of the real trades
                tmp.write_text("".join(x + "\n" for x in lines[:self.archived]), encoding="utf-8")
                atomic_replace(tmp, self.ARCHIVE)
            with open(self.ARCHIVE, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(x) + "\n" for x in closed[self.archived:cut]))
            self.archived = cut
        d = dict(equity=self.book.equity, start=self.book.start, open=self.book.open, closed=closed[self.archived:],
                 archived=self.archived, enabled=self.enabled, last_eval={c: p["last_eval"] for c, p in self.per.items()},
                 signals=self.signals[-80:], events=self.events[-150:], versions=self.versions, funnel=self.funnel)
        tmp = self.FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        atomic_replace(tmp, self.FILE)                    # retries while the backup/antivirus has the file open

    def reset(self):
        with self.lock:
            self.book = strat.Book(10_000.0, self.cfg, self.setups)
            self.signals, self.events = [], []
            if self.ARCHIVE.exists():                     # keep the old archive aside rather than deleting it
                self.ARCHIVE.replace(self.ARCHIVE.with_name(f"{self.ARCHIVE.stem}_reset_{int(time.time())}.jsonl"))
            self.archived = 0
            self.versions = {self.rules_ver: int(time.time() * 1000)}
            self.funnel = self.new_funnel()
            self.memory.reset()
            self.decisions.reset()
            self.save()

    def log(self, kind, coin, text, t=None):
        """One line in the bot's activity log (kind: open / close / skip / miss / info)."""
        self.events.append(dict(t=t or int(time.time() * 1000), kind=kind, coin=coin, text=text))
        del self.events[:-150]

    _px = {}                                              # coin -> (time, price): shared by every bot for 0.5s

    @staticmethod
    def price(coin="BTC"):
        """Live price: the main exchange's mid (same as the order book's mid), else the average of the live books,
        else the last 1m close. Cheap on purpose - every bot asks for every coin every 2 seconds."""
        now = time.time()
        hit = PaperBot._px.get(coin)
        if hit and now - hit[0] < 0.5:
            return hit[1]
        px = book_mid(coin)
        if px is None:
            with LOCK:
                c = COIN[coin]["candles"].get("1m")
            px = float(c["close"].iloc[-1]) if c is not None and len(c) else None
        PaperBot._px[coin] = (now, px)
        return px

    def delta_5m(self, coin, t):
        """Futures buy-minus-sell for the 5m candle starting at t. Uses Coinalyze's 5-minute bar (pulled ~40s after
        the candle closes), or for BTC the five 1-minute bars if those arrive first. None until it's complete:
        Coinalyze also sends the bar that is still forming, so a bar only counts once a pull made after it closed
        has brought it in (oi.settled_until) - before this check, bots judged candles on 1-40s of trades."""
        if t + self.M5 <= oi.settled_until("volume", "5min", coin):
            for row in reversed(oi.volume_series("5m", coin)[-6:]):
                if row[0] == t:
                    return 2 * row[2] - row[1]
        if C.COINS[coin]["futures_1m"] and t + self.M5 <= oi.settled_until("volume", "1min", coin):
            mins = {r[0]: 2 * r[2] - r[1] for r in oi.volume_series("1m", coin) if t <= r[0] < t + self.M5}
            if len(mins) == 5:
                return sum(mins.values())
        return None

    def timing(self, coin, now):
        """Project's learned RSI requirement for one coin, rebuilt only when a new 15m/30m/1h/4h candle has closed."""
        tf_ms = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
        with LOCK:
            cs = COIN[coin]["candles"]
            frames = {tf: cs.get(tf) for tf in tf_ms}
        closed = {tf: f[f["timestamp"] + tf_ms[tf] <= now] for tf, f in frames.items() if f is not None and not f.empty}
        key = tuple((tf, int(f["timestamp"].iloc[-1]) if len(f) else 0) for tf, f in sorted(closed.items()))
        per = self.per[coin]
        if key != per["timing_key"]:
            share = (coin, key, json.dumps(self.timing_cfg, sort_keys=True))
            if PaperBot.TIMING_SHARED.get(coin, (None,))[0] != share:  # Project and its copies learn the same thing:
                PaperBot.TIMING_SHARED[coin] = (share, rtime.RsiTiming(closed, self.timing_cfg))   # build it once
            per["timing"] = PaperBot.TIMING_SHARED[coin][1]
            per["timing_key"] = key
        return per["timing"]

    def context(self, coin, t_eval, d):
        with LOCK:
            cs = COIN[coin]["candles"]
            frames = {tf: cs.get(tf) for tf in ("5m", "15m", "1h", "4h")}
        if any(f is None or f.empty for f in frames.values()):
            return None, None
        now = int(time.time() * 1000)
        tf_ms = {"5m": self.M5, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
        closed = {tf: f[f["timestamp"] + tf_ms[tf] <= now] for tf, f in frames.items()}   # finished candles only
        c5 = closed["5m"].tail(3000)
        if not self.needs_futures:                          # VWAP Reversion only needs 5m candles
            ctx = self.rules.Context(c5, cfg=self.cfg)
            idx = np.where(ctx.t5 == t_eval)[0]
            return ctx, (int(idx[0]) if len(idx) else None)
        delta = {int(r[0]): 2 * r[2] - r[1] for r in oi.volume_series("5m", coin)}
        delta[t_eval] = d                                  # the candle being judged
        tm = self.timing(coin, now) if self.timing_cfg is not None else None
        c15, c1h, c4h = closed["15m"].tail(2000), closed["1h"].tail(1500), closed["4h"].tail(500)
        funding = [tuple(x) for x in oi.funding_series("5m", coin)]
        if isinstance(self.rules.Context, type) and issubclass(self.rules.Context, proj.Context):
            ctx = self.rules.Context.from_shared(self.shared_context(coin, t_eval, d, tm, c5, c15, c1h, c4h, delta, funding),
                                                 cfg=self.cfg, armed=self.per[coin]["armed"])
        else:
            ctx = self.rules.Context(c5, c15, c1h, c4h, delta=delta, funding=funding, timing=tm,
                                     armed=self.per[coin]["armed"], cfg=self.cfg, coin=coin)
        idx = np.where(ctx.t5 == t_eval)[0]
        return ctx, (int(idx[0]) if len(idx) else None)

    def shared_context(self, coin, t_eval, d, tm, c5, c15, c1h, c4h, delta, funding):
        """Project's candles + indicators for this coin and candle, built by whichever Project bot gets there first
        and reused by the others (same data, same base settings -> same numbers). Each bot then adds its own
        settings, watches and extra rule on top (project.Context.from_shared)."""
        last = lambda f: (len(f), int(f["timestamp"].iloc[-1]), float(f["close"].iloc[-1])) if len(f) else (0,)
        base_cfg = tuple(sorted((k, repr(self.cfg.get(k))) for k in proj.CONFIG))
        key = (t_eval, d, id(tm), base_cfg, last(c5), last(c15), last(c1h), last(c4h), len(delta),
               len(funding), funding[-1] if funding else None)
        with PaperBot.SHARED_LOCK:
            hit = PaperBot.SHARED_CTX.get(coin)
            if hit is None or hit[0] != key:
                hit = (key, proj.Context(c5, c15, c1h, c4h, delta=delta, funding=funding, timing=tm, armed={},
                                         cfg=self.cfg, coin=coin))
                PaperBot.SHARED_CTX[coin] = hit
            return hit[1]

    def catch_up(self, now):
        """After the PC sleeps (or anything stalls the bots), replay the missed 1-minute candles through the open
        trades, so a stop or target hit while asleep closes at its own price and time, not at whatever the price
        is on waking. Live-price exits for those coins wait (max 3 min) until the candles for the gap are in.
        Returns the coins whose live-price exits must wait for now."""
        last, self._last_step = self._last_step, now
        if last is not None and now - last > self.GAP_MS and self.book.open:
            g0 = last if self.gap is None else self.gap[0]
            self.gap = (g0, now)
            for c in sorted({strat.coin_of(p) for p in self.book.open}):
                gap_s = (now - last) // 1000
                took = (f"the PC was asleep or busy for {gap_s // 60} min" if gap_s >= 120 else
                        f"the bots were held up for {gap_s}s (PC busy)")
                self.log("info", c, f"{took} - checking the missed candles for this coin's open trades")
        if self.gap is None:
            return set()
        g0, g1 = self.gap
        coins = {strat.coin_of(p) for p in self.book.open}
        with LOCK:
            ready = {c: COIN[c]["full_at"] >= g1 + 4000 for c in coins}
            m1 = {c: COIN[c]["candles"].get("1m") for c in coins}
        if not all(ready.values()) and now - g1 < 3 * 60_000:
            return coins                                  # candles for the gap aren't in yet - wait a little
        for coin in coins:
            df = m1.get(coin)
            if df is None or not len(df):
                continue
            ts = df["timestamp"].to_numpy(dtype=np.int64)
            keep = (ts + 60_000 > g0) & (ts + 60_000 <= now)            # minutes that finished during the gap
            for t, hi, lo, cl in zip(ts[keep], df["high"].to_numpy(dtype=float)[keep],
                                     df["low"].to_numpy(dtype=float)[keep], df["close"].to_numpy(dtype=float)[keep]):
                if not any(strat.coin_of(p) == coin for p in self.book.open):
                    break
                self.book.on_candle(int(t) + 60_000, hi, lo, cl, coin)
        self.gap = None
        return set()

    def wick_exits(self, now, hold=()):
        """Stops and targets also trigger on wicks. The live price is only looked at every couple of seconds (and it's
        the order books' mid), so a quick spike through the stop or target in between used to go unnoticed. Every open
        trade is checked against each 1-minute candle's high and low (Coinbase trades, the forming candle included)
        from the minute after it opened. Each finished candle is checked once, with the stop/target the trade had
        then; after a stop/target move, the minute it happened in is skipped (its earlier prices came before the move).
        If one candle touched both, the stop counts (cautious, as everywhere else)."""
        M = 60_000
        coins = {strat.coin_of(p) for p in self.book.open} - set(hold)
        for coin in coins:
            with LOCK:
                df = COIN[coin]["candles"].get("1m")
            if df is None or not len(df):
                continue
            tail = df.tail(240)
            ts = tail["timestamp"].to_numpy(dtype=np.int64)
            hi, lo = tail["high"].to_numpy(dtype=float), tail["low"].to_numpy(dtype=float)
            for p in [q for q in self.book.open if strat.coin_of(q) == coin]:
                plan = (p["stop"], p["target"])
                if p.get("wick_plan") != list(plan):      # new trade, or its stop/target just moved
                    # from the minute after entry for a trade that just opened; a trade already open before this check
                    # existed, or whose stop/target just moved, from now on (its earlier candles were judged differently)
                    fresh = p.get("wick_plan") is None and not p.get("mgmt") and now - int(p["entry_time"]) < 120_000
                    first = (int(p["entry_time"]) // M + 1) * M if fresh else (now // M + 1) * M
                    p["wick_plan"], p["wick_to"] = list(plan), max(int(p.get("wick_to") or 0), first)
                long = p["side"] == "long"
                for t, h, l in zip(ts, hi, lo):
                    if t < p["wick_to"]:
                        continue
                    done = t + M <= now                   # a finished minute (else: the one still forming)
                    hit_stop = l <= p["stop"] if long else h >= p["stop"]
                    hit_tgt = h >= p["target"] if long else l <= p["target"]
                    if hit_stop or hit_tgt:
                        when = min(int(t) + M, now)
                        x = self.book.exit(p, p["stop"] if hit_stop else p["target"], when, "stop" if hit_stop else "target")
                        x["wick"] = True                  # closed by a candle's wick, not the live price
                        break
                    if done:
                        p["wick_to"] = int(t) + M

    def step(self):
        now = int(time.time() * 1000)
        prices = {c: self.price(c) for c in C.ORDER}
        with self.lock:
            before = len(self.book.closed)
            hold = self.catch_up(now)                     # PC was asleep? replay the gap first
            for coin, px in prices.items():               # exits: each trade only watches its own coin's price
                if px and coin not in hold:
                    self.book.on_price(now, px, coin)
            self.wick_exits(now, hold)                    # ...and the 1m candles' highs/lows, so a quick wick through
                                                          # the stop or target between price checks still counts
            for x in self.book.closed[before:]:
                cx = strat.coin_of(x)
                print(f"{time.strftime('%I:%M:%S %p')}  {self.name.upper()}: closed {cx} {x['setup']} {x['side']} "
                      f"at ${C.fp(x['exit'], cx)} ({x['why']}) {x['r']:+.2f}R  ${x['pnl']:+,.2f}  "
                      f"equity ${self.book.equity:,.2f}")
                why = {"target": "hit target", "stop": "hit stop", "time": "time limit"}.get(x["why"], x["why"])
                self.log("close", cx, f"closed {x['setup'].lower()} {x['side']} at ${C.fp(x['exit'], cx)} - {why} "
                         f"{x['r']:+.2f}R (${x['pnl']:+,.2f})", x["exit_time"])
            moved = False
            if hasattr(self.rules, "manage_price"):       # e.g. Breakeven: watches live prices for its trigger
                for p in list(self.book.open):
                    px = prices.get(strat.coin_of(p))
                    old = (p["stop"], p["target"])
                    note = self.rules.manage_price(p, px, now, self.cfg) if px and strat.coin_of(p) not in hold else None
                    if note:
                        moved = True
                        self.decide(p, self.name, "move", px, now, old_stop=old[0], old_target=old[1], note=note)
                        self.log("manage", strat.coin_of(p), f"{p['setup'].lower()} {p['side']}: {note}")
            if len(self.book.closed) != before or moved:
                self.save()
            try:
                self.memory.step(self.candles_1m, now)    # follow the shadow trades (at most every 20s)
                self.decisions.step(self.candles_1m, now) # ...and both paths of every in-trade decision
                if self.brain is not None:
                    self.brain.keep_fresh(now)            # what it knows is loaded from disk right after a start
            except Exception:
                traceback.print_exc()
            changed = self.check_waiting(now, prices) if self.waiting else False
            if not self.enabled:
                self.status = self.paused_text()
                if changed:
                    self.save()
                return
            for coin in C.ORDER:
                changed |= self.step_coin(coin, now, prices[coin])
            n = len(self.book.open)
            self.status = f"in {n} trade{'s' if n > 1 else ''}" if n else "watching"
            if changed:
                self.save()

    def step_coin(self, coin, now, price):
        """Judge this coin's newest finished 5m candle (once). Returns True if anything worth saving happened."""
        per = self.per[coin]
        last_closed = (now // self.M5) * self.M5 - self.M5      # start time of the newest finished 5m candle
        close_ms = last_closed + self.M5
        if last_closed <= per["last_eval"]:
            return False
        with LOCK:
            loading = COIN[coin]["loading"]
            fresh_at = COIN[coin]["fresh_at"]
        if loading:
            per["status"] = loading
            return False
        if fresh_at < close_ms + 4000 and now - close_ms < 60_000:
            per["status"] = "waiting for the candle to be final at the exchange"
            return False                                  # judge a candle only once the exchange has finalized it
        d = None
        if self.needs_futures:
            state = oi.STATUS.get("state")
            if state in ("no_key", "bad_key"):
                per["status"] = ("no Coinalyze key - add it (open interest panel) so Project can check delta" if state == "no_key"
                                 else "Coinalyze rejected the key - Project can't check delta")
                if now - close_ms >= 4 * 60_000:
                    per["last_eval"] = last_closed
                return False
            if state == "ok" and not oi.SYMBOLS.get(coin):
                per["status"] = f"no futures markets for {coin} on Coinalyze - can't check delta, not trading it"
                per["last_eval"] = last_closed
                return False
            d = self.delta_5m(coin, last_closed)
            if d is None and now - close_ms < 4 * 60_000:
                per["status"] = f"waiting for this candle's futures delta ({(now - close_ms) // 1000}s after close)"
                return False
        if getattr(self.rules, "SEES_TRADES", False):      # the AMD copy follows its own trades (re-entry after a hunt)
            per["armed"]["trades"] = [dict(signal_time=p.get("signal_time"), side=p["side"], why=p.get("why"),
                                           exit_time=p.get("exit_time"), stop=p["stop"])
                                      for p in self.book.closed[-40:] + self.book.open if strat.coin_of(p) == coin]
        ctx, i = self.context(coin, last_closed, d)
        if (ctx is None or i is None) and now - (last_closed + self.M5) < 2 * 60_000:
            per["status"] = "waiting for the candle to arrive"
            return False
        per["last_eval"] = last_closed
        if ctx is not None and i is not None:
            self.update_checklist(coin, ctx, i, last_closed, now, price)
        if self.needs_futures and d is None:
            per["status"] = "watching (skipped a candle: no futures delta from Coinalyze)"
            self.log("miss", coin, f"skipped the {fmt_clock(close_ms)} candle - Coinalyze never sent its futures delta")
            self.count(coin, "missed")
            return True
        if ctx is None or i is None:
            per["status"] = "watching (candle data not ready)"
            return True
        self.manage_open(coin, ctx, i, now, price)
        for sig in ctx.evaluate(i):
            feats = self.features_of(ctx, i, sig, d)
            entry = dict(time=now, coin=coin, setup=sig.setup, side=sig.side, entry=sig.entry, stop=sig.stop,
                         target=sig.target, rr=round(sig.rr, 2), reasons=sig.reasons, taken=False)
            self.count(coin, "found")
            ok, est, plan, use = True, None, None, sig
            if price and self.book.can_open(sig, coin) and self.brain is not None:
                try:
                    if hasattr(self.brain, "plan"):      # the Learned Filter: also decides where to enter and exit
                        plan = self.brain.plan(coin, sig, feats, now)
                        ok, why, est = plan["take"], plan.get("reason", ""), plan["est"]
                        use = self.placed(sig, plan)
                    else:
                        ok, why, est = self.brain.judge(coin, sig, feats, now)
                except Exception as e:                    # the brain must never stop the bot from trading
                    ok, est, plan, use = True, dict(state="error", text=f"brain error: {type(e).__name__}: {e}"), None, sig
                if not ok:
                    self.brain.stats["skipped"] += 1
            flip = None
            opp = self.opposite_open(coin, sig.side) if price and ok and self.brain is not None else []
            if opp and self.book.can_open(sig, coin):
                # already in a trade the other way on this coin: the brain decides which one to be in
                try:
                    choice, fwhy, _ = self.brain.compare(coin, opp, price, use, feats, now)
                except Exception as e:                    # never let the comparison stop the bot: keep what's open
                    choice, fwhy = "keep", f"the brain: couldn't compare ({type(e).__name__}) - kept the open trade"
                if choice == "flip":
                    flip = fwhy
                    entry["flip"] = fwhy
                else:
                    ok, why = False, fwhy
            if price and not ok:
                entry["skip"] = why
            elif price and plan and plan["depth_r"] > 0 and self.book.can_open(sig, coin):
                entry["waiting"] = True                   # memory says a better price usually comes: wait for it
                self.wait_for_entry(coin, sig, use, plan, feats, est, now)
                if flip:
                    self.waiting[-1]["flip"] = flip       # close the other-way trade once this one fills
            elif price and self.book.can_open(sig, coin):
                pos = self.book.enter(use, price, now, coin)
                entry["taken"] = pos is not None
                if pos:
                    pos["flip_rules"] = True              # opened under the switch rule (older trades are left alone)
                    pos["rules_ver"] = self.rules_ver     # which version of the settings took this trade
                    pos["features"] = feats               # the setup's numbers when it was taken (Patterns tab)
                    if est is not None:
                        pos["brain"] = est                # the brain's odds of target / stop at entry (trade review)
                    self.memory.add(coin, sig, "taken", "taken", feats, self.rules_ver, price, now)
                    self.count(coin, "taken")
                    print(f"{time.strftime('%I:%M:%S %p')}  {self.name.upper()}: opened {coin} {sig.setup} {sig.side} at "
                          f"${C.fp(pos['entry'], coin)}  stop ${C.fp(sig.stop, coin)}  target ${C.fp(sig.target, coin)}  "
                          f"({pos['qty']:.4f} {coin}, risk ${pos['risk_usd']:,.0f})")
                    self.log("open", coin, f"opened {sig.setup.lower()} {sig.side} at ${C.fp(pos['entry'], coin)} - stop "
                             f"${C.fp(sig.stop, coin)}, target ${C.fp(sig.target, coin)}, risking ${pos['risk_usd']:,.0f}")
                    if flip:
                        self.close_for_flip(coin, sig.side, price, now, flip, ctx, i)
                else:
                    entry["skip"] = getattr(self.book, "reject", None) or "the account refused the fill"
            elif not price:
                entry["skip"] = "no live price"
            else:
                entry["skip"] = self.why_not(sig, coin)
            if entry.get("skip"):
                self.log("skip", coin, f"{sig.setup.lower()} {sig.side} signal not taken - {entry['skip']}")
                self.count(coin, "skip", journal.skip_kind(entry["skip"]))
                self.memory.add(coin, sig, entry["skip"], journal.skip_kind(entry["skip"]), feats, self.rules_ver, price, now)
            self.signals.append(entry)
        for sig in getattr(ctx, "blocked", []):            # setups a gate turned down (if the rules report any)
            self.signals.append(dict(time=now, coin=coin, setup=sig.setup, side=sig.side, entry=sig.entry, stop=sig.stop,
                                     target=sig.target, rr=round(sig.rr, 2), reasons=sig.reasons, taken=False, blocked=True))
            self.count(coin, "found")
            self.count(coin, "skip", "blocked")
            self.memory.add(coin, sig, "turned down by this bot's extra rule", "blocked", self.features_of(ctx, i, sig, d),
                            self.rules_ver, price, now)
        if hasattr(ctx, "drawings"):                      # lines/levels this bot draws on the chart
            try:
                per["drawings"] = dict(candle=last_closed, items=ctx.drawings(i))
            except Exception as e:
                per["drawings"] = dict(candle=last_closed, items=[], error=f"{type(e).__name__}: {e}")
        if self.timing_cfg is not None:
            per["gate"] = self.timing(coin, now).summary(now, price)
            if hasattr(self.rules, "waiting_summary"):
                per["gate"]["waiting"] = self.rules.waiting_summary(per["armed"])
        mine = [p for p in self.book.open if strat.coin_of(p) == coin]
        per["status"] = f"in {len(mine)} trade{'s' if len(mine) > 1 else ''}" if mine else "watching"
        return True

    def manage_open(self, coin, ctx, i, now, price):
        """Bots that manage trades (Smart Exits, Breakeven) re-judge this coin's open trades on each 5m close;
        then a bot's brain checks whether to bank the profit (similar past trades usually came back to the stop).
        The Learned Filter also manages its trades from the decision log of every bot (stop/target moves, exits)."""
        self._manage_rules(coin, ctx, i, now, price)
        if self.brain is None:
            return
        for p in [p for p in self.book.open if strat.coin_of(p) == coin]:
            px = price or float(ctx.c[i])
            why = None
            try:
                why = self.brain.exit_check(p, px, now)
                if not why and hasattr(self.brain, "manage"):
                    act = self.brain.manage(p, px, self.features_of(ctx, i, self.as_signal(p, ctx, i, px), None), now)
                    if act and act[0] == "exit":
                        why = act[1]
                    elif act:
                        old = (p["stop"], p["target"])
                        note = clones.move(p, now, stop=act[1], target=act[2], why=act[3])
                        if note:
                            self.decide(p, "brain", "move", px, now, ctx, i, old_stop=old[0], old_target=old[1], note=act[3])
                            self.log("manage", coin, f"{p['setup'].lower()} {p['side']}: {note}")
                        continue
            except Exception:
                traceback.print_exc()
                continue
            if not why:
                self.hold_check(p, px, now, ctx, i)
                continue
            if why:
                self.decide(p, "brain", "exit", px, now, ctx, i, note=why)
                x = self.book.exit(p, price or float(ctx.c[i]), now, "managed exit")
                x["exit_note"] = why
                print(f"{time.strftime('%I:%M:%S %p')}  {self.name.upper()}: closed {coin} {x['setup']} {x['side']} early "
                      f"at ${C.fp(x['exit'], coin)} {x['r']:+.2f}R - {why}")
                self.log("close", coin, f"closed {x['setup'].lower()} {x['side']} early at ${C.fp(x['exit'], coin)} - "
                         f"{why} {x['r']:+.2f}R (${x['pnl']:+,.2f})", x["exit_time"])

    def _manage_rules(self, coin, ctx, i, now, price):
        if not hasattr(self.rules, "manage_candle"):
            return
        for p in [p for p in self.book.open if strat.coin_of(p) == coin]:
            old = (p["stop"], p["target"])
            try:
                res = self.rules.manage_candle(ctx, i, p, self.cfg)
            except Exception:
                traceback.print_exc()
                continue
            px = price or float(ctx.c[i])
            if isinstance(res, tuple) and res[0] == "exit":
                self.decide(p, self.name, "exit", px, now, ctx, i, note=res[1])
            elif (p["stop"], p["target"]) != old:
                self.decide(p, self.name, "move", px, now, ctx, i, old_stop=old[0], old_target=old[1], note=str(res or ""))
            if isinstance(res, tuple) and res[0] == "exit":
                x = self.book.exit(p, px, now, "managed exit")
                x["exit_note"] = res[1]
                print(f"{time.strftime('%I:%M:%S %p')}  {self.name.upper()}: closed {coin} {x['setup']} {x['side']} early "
                      f"at ${C.fp(x['exit'], coin)} {x['r']:+.2f}R - {res[1]}")
                self.log("close", coin, f"closed {x['setup'].lower()} {x['side']} early at ${C.fp(x['exit'], coin)} - "
                         f"{res[1]} {x['r']:+.2f}R (${x['pnl']:+,.2f})", x["exit_time"])
            elif res:
                self.log("manage", coin, f"{p['setup'].lower()} {p['side']}: {res}")

    @staticmethod
    def as_signal(p, ctx, i, px):
        """An open trade, seen as a setup at this candle (to re-measure the snapshot numbers for a decision)."""
        return strat.Signal(p["setup"], p["side"], int(ctx.t5[i]) + 300_000, float(px), float(p["stop"]), float(p["target"]), {})

    def decide(self, p, rule, action, px, now, ctx=None, i=None, old_stop=None, old_target=None, note=""):
        """Quietly write one in-trade decision to the decision log (never allowed to disturb trading)."""
        try:
            feats = self.features_of(ctx, i, self.as_signal(p, ctx, i, px), None) if ctx is not None and i is not None else {}
            return self.decisions.record(self.key, dict(p, coin=strat.coin_of(p)), rule, action, px, now, feats,
                                         old_stop, old_target, note)
        except Exception:
            traceback.print_exc()

    def hold_check(self, p, px, now, ctx, i):
        """A 'hold' decision when an open trade first reaches +0.5R, +1R or -0.5R (at most 3 per trade): kept the plan
        instead of closing - so the learner sees both choices, not only the times a bot acted."""
        risk = abs(p["entry"] - float(p.get("orig_stop", p["stop"])))
        if risk <= 0:
            return
        r = (1 if p["side"] == "long" else -1) * (px - p["entry"]) / risk
        done = p.setdefault("held_at", [])
        for m in tmem.HOLD_MARKS:
            if m not in done and ((m > 0 and r >= m) or (m < 0 and r <= m)):
                done.append(m)
                self.decide(p, self.name if hasattr(self.rules, "manage_candle") else "brain", "hold", px, now, ctx, i,
                            note=f"kept the plan at {r:+.2f}R")

    @staticmethod
    def placed(sig, plan):
        """The setup with the Learned Filter's entry / stop / target placement (only ever a tighter stop, a closer
        target, or a better entry than the rules planned)."""
        if not plan or (plan["depth_r"], plan["stop_frac"], plan["target_frac"]) == (0.0, 1.0, 1.0):
            return sig
        s = 1 if sig.side == "long" else -1
        risk, reward = abs(sig.entry - sig.stop), abs(sig.target - sig.entry)
        return strat.Signal(sig.setup, sig.side, sig.time, sig.entry - s * plan["depth_r"] * risk,
                            sig.entry - s * plan["stop_frac"] * risk, sig.entry + s * plan["target_frac"] * reward,
                            dict(sig.reasons, learned=plan["note"], planned=f"entry {C.fp(sig.entry)} · stop {C.fp(sig.stop)} · "
                                                                            f"target {C.fp(sig.target)}"))

    def wait_for_entry(self, coin, sig, use, plan, feats, est, now):
        wait = int(self.cfg.get("lf_wait_min", 30)) * 60_000
        self.waiting.append(dict(coin=coin, orig=sig, sig=use, feats=feats, est=est, until=now + wait))
        self.memory.add(coin, sig, "waiting for a better entry", "limit", feats, self.rules_ver, self.price(coin), now)
        self.log("info", coin, f"{sig.setup.lower()} {sig.side}: waiting up to {wait // 60_000} min for ${C.fp(use.entry, coin)} - "
                 f"{plan['note']}")

    def check_waiting(self, now, prices):
        """Entries the Learned Filter is waiting on: fill at the better price, or give up (stop reached first / too long)."""
        changed = False
        for w in list(self.waiting):
            coin, sig = w["coin"], w["sig"]
            px = prices.get(coin)
            if not px:
                continue
            s = 1 if sig.side == "long" else -1
            gone = None
            if s * (px - sig.stop) <= 0:
                gone = "price reached the stop before the better entry came"
            elif s * (px - sig.entry) <= 0:
                if self.book.can_open(sig, coin):
                    pos = self.book.enter(sig, px, now, coin)
                    if pos:
                        pos.update(rules_ver=self.rules_ver, features=w["feats"], brain=w["est"], flip_rules=True)
                        if w.get("flip"):
                            self.close_for_flip(coin, sig.side, px, now, w["flip"])
                        self.memory.relabel(coin, w["orig"].setup, w["orig"].side, w["orig"].time, "taken")
                        self.count(coin, "taken")
                        self.log("open", coin, f"opened {sig.setup.lower()} {sig.side} at ${C.fp(pos['entry'], coin)} (the better "
                                 f"entry it waited for) - stop ${C.fp(sig.stop, coin)}, target ${C.fp(sig.target, coin)}")
                    else:
                        gone = getattr(self.book, "reject", None) or "the account refused the fill"
                else:
                    gone = self.why_not(sig, coin)
            elif now >= w["until"] or not self.enabled:
                gone = "the better entry never came (waited long enough)"
            if gone or s * (px - sig.entry) <= 0:
                self.waiting.remove(w)
                changed = True
            if gone:
                self.log("skip", coin, f"{sig.setup.lower()} {sig.side} not taken - {gone}")
                self.count(coin, "skip", "unfilled")
        return changed

    @staticmethod
    def features_of(ctx, i, sig, d):
        """The setup's numbers (trade_memory.features) - never allowed to stop the bot from trading."""
        try:
            return tmem.features(ctx, i, sig, d)
        except Exception as e:
            return dict(error=f"{type(e).__name__}: {e}")

    @staticmethod
    def candles_1m():
        with LOCK:
            return {c: COIN[c]["candles"].get("1m") for c in C.ORDER}

    def opposite_open(self, coin, side):
        """Open trades on this coin pointing the other way that the switch rule applies to (trades opened before the
        rule existed have no flip_rules mark and are left to finish as before)."""
        return [p for p in self.book.open if strat.coin_of(p) == coin and p["side"] != side and p.get("flip_rules")]

    def close_for_flip(self, coin, side, price, now, why, ctx=None, i=None):
        """The new trade is open: close the other-way trade(s) the brain chose to give up."""
        for p in self.opposite_open(coin, side):
            self.decide(p, "brain", "exit", price, now, ctx, i, note=why)
            x = self.book.exit(p, price, now, "managed exit")
            x["exit_note"] = why
            print(f"{time.strftime('%I:%M:%S %p')}  {self.name.upper()}: closed {coin} {x['setup']} {x['side']} to switch "
                  f"to a {side} at ${C.fp(x['exit'], coin)} {x['r']:+.2f}R")
            self.log("close", coin, f"closed {x['setup'].lower()} {x['side']} at ${C.fp(x['exit'], coin)} to switch to the "
                     f"{side} - {why} {x['r']:+.2f}R (${x['pnl']:+,.2f})", x["exit_time"])

    def why_not(self, sig, coin):
        """Which account rule stopped a valid signal."""
        b = self.book
        if len(b.open) >= self.cfg["max_open"]:
            return f"already {len(b.open)} trades open (max {self.cfg['max_open']} across all coins)"
        if any(strat.coin_of(p) == coin and p["setup"] == sig.setup and p["side"] == sig.side for p in b.open):
            return f"already in a {coin} {sig.setup.lower()} {sig.side}"
        return f"cooldown - a {coin} {sig.setup.lower()} {sig.side} closed less than {self.cfg['cooldown_min']} min ago"

    def update_checklist(self, coin, ctx, i, candle, now, price):
        try:
            cards = ctx.diagnose(i)
        except Exception as e:                            # the checklist must never stop the bot from trading
            self.per[coin]["checklist"] = dict(candle=candle, judged=now, cards=[], error=f"{type(e).__name__}: {e}")
            return
        self.per[coin]["checklist"] = dict(candle=candle, judged=now, cards=cards)

    def paused_text(self):
        n = len(self.book.open)
        return f"paused - no new trades (still managing {n} open)" if n else "paused - no new trades"

    def run(self):
        while True:
            try:
                self.step()
            except Exception:
                traceback.print_exc()
            time.sleep(2)                                 # exits are checked against live prices every 2s

    def open_with_pnl(self, prices=None):
        prices = prices or {c: self.price(c) for c in C.ORDER}
        out = []
        for p in self.book.open:
            coin = strat.coin_of(p)
            px = prices.get(coin)
            # what you'd bank closing now: entry fee already paid + the exit fee and slippage you'd pay (same as the journal)
            exit_cost = px * p["qty"] * (self.cfg["fee_pct"] + self.cfg["slippage_pct"]) / 100 if px else 0.0
            u = (((px - p["entry"]) if p["side"] == "long" else (p["entry"] - px)) * p["qty"] - p["fees"] - exit_cost) if px else 0.0
            out.append(dict(p, coin=coin, price=px, unrealized=u, unrealized_r=u / p["risk_usd"] if p["risk_usd"] else 0))
        return out

    OPEN_KEYS = ("coin", "setup", "side", "entry_time", "entry", "stop", "target", "qty", "unrealized", "unrealized_r", "price")
    MARK_KEYS = ("setup", "side", "entry_time", "exit_time", "r", "pnl")

    def snapshot(self, coin=None, full=True):
        """What the bot panel needs. coin: only that coin's checklist/drawings/trade markers (None = every coin).
        full=False (bots whose tab isn't open): just the numbers, open trades and chart drawings - kept small because
        the page asks every 2 seconds. Every trade's full details are on the journal page."""
        prices = {c: self.price(c) for c in C.ORDER}
        key = (coin, full)
        if not self.lock.acquire(timeout=self.SNAP_WAIT_S):
            # the bot is busy thinking (a 5m close): show its last numbers instead of freezing the page until it's done
            hit = self._snaps.get(key) if hasattr(self, "_snaps") else None
            if hit is not None:
                return hit
            self.lock.acquire()
        try:
            out = self._snapshot(coin, full, prices)
        finally:
            self.lock.release()
        self.__dict__.setdefault("_snaps", {})[key] = out
        return out

    SNAP_WAIT_S = 0.02                                    # how long the panel waits for a busy bot before using its last numbers
                                                          # (short: /api/bots asks all 8 bots in a row, so waits add up)

    def _snapshot(self, coin, full, prices):
        if True:                                          # (called with self.lock held)
            st = self.book.stats()
            opens = [{k: p.get(k) for k in self.OPEN_KEYS} for p in self.open_with_pnl(prices)]
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
            mine = [x for x in self.book.closed[-300:] if coin is None or strat.coin_of(x) == coin][-60:]
            closed = [dict({k: x.get(k) for k in self.MARK_KEYS}, coin=strat.coin_of(x)) for x in mine]
            coins = {}
            for c, p in self.per.items():
                if coin is not None and c != coin:
                    continue
                coins[c] = dict(status=p["status"], drawings=p["drawings"])
                if full:
                    coins[c].update(gate=p["gate"], checklist=p["checklist"])
            out = dict(key=self.key, name=self.name, enabled=self.enabled, status=self.status, equity=self.book.equity,
                       start=self.book.start, open=opens, closed=closed,
                       stats={k: st[k] for k in ("trades", "wins", "win_rate", "pnl", "return_pct", "avg_r")},
                       pnl_today=sum(x["pnl"] for x in self.book.closed if x["exit_time"] >= today),
                       max_open=self.cfg["max_open"], coin_status={c: p["status"] for c, p in self.per.items()}, coins=coins)
            if full:
                sig = [x for x in self.signals[-60:] if x.get("blocked") and (coin is None or x.get("coin", "BTC") == coin)]
                out.update(events=self.events[-10:], signals=sig[-3:], risk_pct=self.cfg["risk_pct"], fee_pct=self.cfg["fee_pct"],
                           exposure=self.book.exposure(), max_leverage=self.cfg["max_leverage"])
            return out


BOTS = {}
STRAT_NAMES = {"b2": "VWAP mean reversion",
               "b3": "Reaction reversals at 15m+ highs/lows/imbalances + trend continuation · learned RSI timing + delta",
               **{k: desc for k, _, _, desc, _ in clones.CLONES}}


SETTING_KEYS = ("risk_pct", "min_rr", "max_open", "max_leverage", "max_hold_h", "cooldown_min", "fee_pct", "slippage_pct")
CLONE_KEYS = {k for k, *_ in clones.CLONES}


def bot_settings(k, cfg):
    """Settings shown on the dashboard's Rules tab: a copy's own tuning numbers first, then the shared account rules."""
    own = [(n, v) for n, v in cfg.items() if n not in proj.CONFIG] if k in CLONE_KEYS else []
    return [dict(name=n, value=v, own=True) for n, v in own] + \
           [dict(name=n, value=cfg[n], own=False) for n in SETTING_KEYS if n in cfg]


def journal_data(coin=None):
    raw = []
    prices = {c: PaperBot.price(c) for c in C.ORDER}       # live prices, so open trades show what they're worth now
    for k, b in BOTS.items():
        with b.lock:                                      # copy under the lock; the maths happens outside it
            raw.append(dict(key=k, name=b.name, strat=STRAT_NAMES.get(k, ""), start=b.book.start, equity=b.book.equity,
                            closed=list(b.book.closed), open=b.open_with_pnl(prices), cfg=b.cfg,
                            events=list(b.events), funnel=json.loads(json.dumps(b.funnel)), rules_ver=b.rules_ver,
                            versions=dict(b.versions), enabled=b.enabled, settings=bot_settings(k, b.cfg),
                            control="b3" if k in CLONE_KEYS else None,
                            shadows=b.memory.finished(), shadows_open=list(b.memory.open),
                            brain=b.brain.summary() if b.brain is not None else None))
    decisions = []                                        # every bot's in-trade decisions (once, not once per bot)
    for k, b in BOTS.items():
        decisions += [dict(bot=k, rule=x["rule"], kind=x["kind"], value=x["value"], t=x["t"], coin=x["coin"])
                      for x in b.decisions.finished()]
    return journal.dashboard(raw, coin, now=int(time.time() * 1000), decisions=decisions)


def trade_detail(bot_key, tid):
    b = BOTS.get(bot_key)
    if not b:
        return None
    with b.lock:
        t = next((x for x in b.book.closed + b.book.open if journal.trade_id(x) == tid), None)
        t = dict(t) if t else None
    if t is None:
        return None
    coin = strat.coin_of(t)
    with LOCK:
        cs = COIN[coin]["candles"]
        c1, c5, c15 = cs.get("1m"), cs.get("5m"), cs.get("15m")
    now = int(time.time() * 1000)
    return dict(trade=dict(t, coin=coin), a=journal.analyze(t, c1, c5, c15, b.cfg, now, b.price(coin)))


def make_bots():
    bots = {
        # Bot 1 was retired; its old trades stay in data/paper/account.json (old Bot 3: rsi_timing_account.json)
        "b2": PaperBot("b2", "VWAP Reversion", strat_vwap, strat_vwap.CONFIG, strat_vwap.SETUPS, "vwap_account.json",
                       needs_futures=False, brain=True),
        # Project = your own strategy (project.py): reaction reversals + trend continuation, learned RSI timing + delta
        "b3": PaperBot("b3", "Project", proj, proj.CONFIG, proj.SETUPS, "project_account.json", needs_futures=True,
                       timing_cfg={}),
        # the experiment: copies of Project (b3 = the control group), each with one extra rule (project_clones.py).
        # Each has its own $10,000 paper account so the results compare fairly.
        # Every bot except Project has a brain (trade_brain.py) that uses its memory for entries and exits.
        # The Learned Filter (b8) gets the harder-working brain, which also reads Project's memory (read only).
        **{k: PaperBot(k, r.NAME, r, r.CONFIG, r.SETUPS, fname, needs_futures=True, timing_cfg={},
                       brain="learned" if k == "b8" else True)
           for k, r, fname, _, _ in clones.CLONES},
    }
    for b in bots.values():                               # every brain also studies the trades its bot closed in the past
        b.past = tmem.PastTrades(b.FILE, b.cfg) if b.brain is not None else None
    if "b8" in bots and bots["b8"].cfg.get("lf_uses_project_memory"):
        # the Learned Filter reads every Project-family bot's memory (read only), not VWAP's (a different strategy)
        bots["b8"].brain.others += [bots[k].memory for k in PAST_FAMILY if k in bots]
    for b in bots.values():
        if b.past is not None:
            b.brain.others.append(b.past)
    if "b8" in bots:                                      # it learns trade management from every bot's decisions
        bots["b8"].brain.decision_logs = [b.decisions for k, b in bots.items() if k in PAST_FAMILY + ("b8",)]  # not VWAP's
    return bots


PAST_FAMILY = ("b3", "b4", "b5", "b6", "b7")              # Project + its copies: the same setups the Learned Filter judges


def past_sources(key):
    """Whose closed trades a bot's brain studies: its own; the Learned Filter: Project and all its copies (Project's
    plan first, so it wins when two bots took the same setup) plus its own."""
    return PAST_FAMILY + ("b8",) if key == "b8" else (key,)


def study_past(bots, wait_s=1800, poll_s=10):
    """Background, once per start: give every brain the trades its bot (for the Learned Filter: Project and every copy)
    closed that it hasn't learned from yet. Waits for the candle history to load first. Quiet apart from one line each."""
    todo = [b for b in bots.values() if getattr(b, "past", None) is not None]
    if not todo:
        return {}
    tf_ms = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
    t_end = time.time() + wait_s
    while time.time() < t_end:
        with LOCK:
            ready = all(COIN[c]["loading"] is None and all(COIN[c]["candles"].get(tf) is not None and len(COIN[c]["candles"][tf])
                                                           for tf in tf_ms) for c in C.ORDER)
        if ready:
            break
        time.sleep(poll_s)
    now = int(time.time() * 1000)
    ctxs = {}

    def ctx_maker(vwap):
        def ctx_for(coin):
            if (coin, vwap) not in ctxs:
                try:
                    with LOCK:
                        cs = COIN[coin]["candles"]
                        fr = {tf: cs.get(tf) for tf in tf_ms}
                    if any(f is None or f.empty for f in fr.values()):
                        ctxs[(coin, vwap)] = None
                    else:
                        fr = {tf: f[f["timestamp"] + tf_ms[tf] <= now] for tf, f in fr.items()}
                        if vwap:
                            ctxs[(coin, vwap)] = strat_vwap.Context(fr["5m"], cfg=strat_vwap.CONFIG)
                        else:
                            delta = {int(r[0]): 2 * r[2] - r[1] for r in oi.volume_series("5m", coin)}
                            funding = [tuple(x) for x in oi.funding_series("5m", coin)]
                            ctxs[(coin, vwap)] = proj.Context(fr["5m"], fr["15m"], fr["1h"], fr["4h"], delta=delta,
                                                              funding=funding, timing=None, armed={}, cfg=proj.CONFIG, coin=coin)
                except Exception as e:
                    print(f"  couldn't rebuild {coin} history for past trades ({type(e).__name__}: {e})")
                    ctxs[(coin, vwap)] = None
            return ctxs[(coin, vwap)]
        return ctx_for

    def candles_for(coin):
        with LOCK:
            cs = COIN[coin]["candles"]
            return {"1m": cs.get("1m"), "5m": cs.get("5m")}

    out = {}
    for b in todo:
        trades = []
        for k in past_sources(b.key):
            src = bots.get(k)
            if src is not None:
                with src.lock:
                    trades += [(k, dict(x)) for x in src.book.closed]
        known = set()
        for m in [b.memory] + [o for o in b.brain.others if isinstance(o, tmem.SetupMemory)]:
            owner = next((x for x in bots.values() if x.memory is m), b)
            with owner.lock:
                known |= {tmem.SetupMemory.key(x) for x in m.done + m.open}
        n = b.past.study(trades, known, ctx_maker(not b.needs_futures), candles_for, now)
        out[b.key] = n
        if n:
            who = "Project and its copies" if b.key == "b8" else "this bot"
            with b.lock:
                b.brain.note(now, f"studied {n} past trades from {who} (closed before it could watch them)")
            print(f"  {b.name}: its brain studied {n} past trades")
    return out


# ---------------- web server ----------------

def summary(coin="BTC", ex_filter=None):
    book = aggregate_book(coin, ex_filter)
    with LOCK:
        candles = COIN[coin]["candles"]
        loading = COIN[coin]["loading"]
    now = datetime.now(timezone.utc)
    with LOCK:
        counts = dict(COIN[coin]["counts"])
    dr = DATACHECK["report"]
    out = dict(coin=coin, sessions=active_sessions(now), server_time=int(now.timestamp() * 1000), loading=loading, counts=counts,
               datacheck=dict(worst=dr["worst"], warn=dr["counts"]["warn"], bad=dr["counts"]["bad"]) if dr else None,
               bucket=C.bucket(coin), decimals=C.decimals(coin) if C.bucket(coin) else 2)
    if book:
        mid = book["mid"]
        near = [(sd, p, z, book["parts"][(sd, p)]) for sd, p, z in book["rows"] if abs(p - mid) / mid <= 0.008]
        out.update(mid=mid, walls=book["walls"], book_ts=book["ts"], live_ex=book["live_names"],
                   ladder=sorted(near, key=lambda r: (-r[1], r[0] == "bid")))   # asks above bids, +/-0.8%
        if ex_filter is None:
            C.learn_tiers(coin, [z for _, _, z in book["rows"]], time.time())
        tiers = C.tiers(coin) or []
        if tiers:
            big = [dict(side=sd, price=p, size=z) for sd, p, z in book["rows"] if z >= tiers[0]]
            out.update(big=sorted(big, key=lambda b: -b["size"])[:40])
        out["tiers"] = tiers
    out["exchanges"] = exchange_list(coin)
    out["session_levels"] = session_levels(candles.get("1m"), now)
    c15 = candles.get("15m")
    if c15 is not None and len(c15) > 96:
        out["change24h"] = float(c15["close"].iloc[-1] / c15["close"].iloc[-97] - 1) * 100
    return out


def coins_overview():
    """For the coin picker: price, 24h change and whether data is still loading, for every coin."""
    out = []
    for coin in C.ORDER:
        with LOCK:
            c15 = COIN[coin]["candles"].get("15m")
            loading = COIN[coin]["loading"]
        px = PaperBot.price(coin)
        chg = None
        if c15 is not None and len(c15) > 96:
            chg = float(c15["close"].iloc[-1] / c15["close"].iloc[-97] - 1) * 100
        out.append(dict(coin=coin, name=C.COINS[coin]["name"], price=px, change24h=chg, loading=loading,
                        decimals=C.decimals(coin) if C.bucket(coin) else 2, bucket=C.bucket(coin),
                        open_trades=sum(1 for b in BOTS.values() for p in b.book.open if strat.coin_of(p) == coin)))
    return out


def health():
    """How fresh every data source is, per coin - for the 'Data health' panel (click the live dot)."""
    now_ms = int(time.time() * 1000)
    st = oi.STATUS
    out = dict(now=now_ms, futures=dict(state=st.get("state"), message=st.get("message", "")), coins=[],
               datacheck=dict(report=DATACHECK["report"], running=DATACHECK["running"] or bool(DATACHECK["asked"])),
               backup=dict(status=BACKUP["status"], running=BACKUP["running"] or bool(BACKUP["asked"]),
                           every_h=bk.EVERY_S // 3600))
    for coin in C.ORDER:
        with LOCK:
            cs = COIN[coin]
            books = {cs["names"].get(k, k): now_ms - v["ts"] for k, v in cs["books"].items()}
            row = dict(coin=coin, loading=cs["loading"], candle_err=cs["candle_err"],
                       candles_age=(now_ms - cs["fresh_at"]) if cs["fresh_at"] else None,
                       saved_age=(now_ms - cs["full_at"]) if cs["full_at"] else None,
                       books=books, book_exchanges=len(cs["stores"]))
            c5 = cs["candles"].get("5m")
        if c5 is not None and len(c5):
            closed = c5[c5["timestamp"] + 300_000 <= now_ms]
            row["last_5m"] = int(closed["timestamp"].iloc[-1]) if len(closed) else None
        vs = oi.volume_series("5m", coin)
        row["delta_last"] = int(vs[-1][0]) if vs else None                 # newest 5m candle with futures delta
        row["futures_markets"] = len(oi.SYMBOLS.get(coin, []))
        row["bots"] = {b.name: dict(status=b.per[coin]["status"], judged=b.per[coin]["last_eval"] or None)
                       for b in BOTS.values()}
        out["coins"].append(row)
    return out


DATACHECK = {"report": None, "running": False, "asked": 0.0}


def run_data_check():
    """One pass of the data check over what's already in memory - no exchange or Coinalyze requests."""
    t0 = time.time()
    now_ms = int(t0 * 1000)
    issues = []
    opened = all_open_trades()["rows"]
    for coin in C.ORDER:
        with LOCK:
            cs = COIN[coin]
            frames = dict(cs["candles"])
            books = {k: dict(mid=v["mid"], ts=v["ts"]) for k, v in cs["books"].items()}
            names, loading, started = dict(cs["names"]), cs["loading"], bool(cs["stores"] or cs["candles"])
        if not started and loading:
            continue                                          # coin not followed this run
        gaps = {tf: dchk.known_gaps(C.COINS[coin]["symbol"], tf, fc.DATA_DIR) for tf in dchk.CHECK_TFS}
        issues += dchk.check_candles(coin, frames, now_ms, loading=bool(loading), gaps=gaps)
        c1 = frames.get("1m")
        last = float(c1["close"].iloc[-1]) if c1 is not None and len(c1) else None
        issues += dchk.check_prices(coin, books, last if not loading else None, now_ms, names)
        if oi.STATUS.get("state") == "ok":
            issues += dchk.check_futures(coin, oi.volume_series("5m", coin), frames.get("5m"), now_ms,
                                         has_markets=bool(oi.SYMBOLS.get(coin)))
        issues += dchk.check_exits(coin, [dict(r, bot=r["bot_name"]) for r in opened if r["coin"] == coin],
                                   PaperBot.price(coin))
    rep_ = dchk.summarize(issues, now_ms, time.time() - t0)
    dchk.save(rep_)
    return rep_


def data_check_worker():
    """Runs the data check every 30 minutes (first run 3 minutes after start), or sooner when asked from the page."""
    next_run, first = time.time() + dchk.FIRST_RUN_S, True
    while True:
        asked = DATACHECK["asked"]
        if time.time() >= next_run or asked:
            DATACHECK["running"], DATACHECK["asked"] = True, 0.0
            try:
                rep_ = run_data_check()
                prev = DATACHECK["report"]
                DATACHECK["report"] = rep_
                bad = rep_["counts"]["warn"] or rep_["counts"]["bad"]
                if first or bad or (prev and prev["worst"] != rep_["worst"]):
                    print(f"{time.strftime('%I:%M:%S %p')}  data check: {dchk.describe(rep_)}"
                          + (" - details in the Data health panel (click the live dot)" if bad else ""))
                first = False
            except Exception:
                traceback.print_exc()
            DATACHECK["running"] = False
            next_run = time.time() + dchk.EVERY_S
            if DATACHECK["report"]:
                DATACHECK["report"]["next_at"] = int(next_run * 1000)
        time.sleep(2)


BACKUP = {"status": None, "running": False, "asked": 0.0}


def backup_worker():
    """Brings the backup (a mirror of data/ in OneDrive, only new or changed files copied) up to date once a day,
    first check 10 minutes after start, or right away when asked from the page. Never includes key files."""
    BACKUP["status"] = bk.load_status()
    next_check = time.time() + bk.FIRST_CHECK_S
    while True:
        asked = BACKUP["asked"]
        if asked or (time.time() >= next_check and bk.is_due()):
            BACKUP["running"], BACKUP["asked"] = True, 0.0
            try:
                BACKUP["status"] = bk.make_backup(say=lambda *_: None)
                print(f"{time.strftime('%I:%M:%S %p')}  {bk.describe(BACKUP['status'])}")
            except Exception:
                traceback.print_exc()
            BACKUP["running"] = False
        if time.time() >= next_check:
            next_check = time.time() + 15 * 60          # see if a backup is due every 15 minutes
        time.sleep(2)


WEEKLY = dict(running=False, last=None)


def weekly_review_worker(check_s=15 * 60):
    """Every Monday from 00:30 (this PC's time; or as soon as the terminal is running after that) it reviews the week
    just ended: weekly_review.py replays each bot's setups through its start-of-week and end-of-week brain. It runs as
    a separate low-priority process so the terminal and the bots never slow down, and it only reads the bots' files."""
    import subprocess
    import weekly_review as wr
    time.sleep(10 * 60)                                   # let the terminal settle after a start first
    while True:
        try:
            if wr.due(HERE):
                WEEKLY["running"] = True
                flags = 0x00004000 | 0x08000000 if sys.platform == "win32" else 0   # below-normal priority, no window
                r = subprocess.run([sys.executable, str(HERE / "weekly_review.py"), "--quiet"], cwd=str(HERE),
                                   creationflags=flags, timeout=3600, capture_output=True, text=True)
                WEEKLY.update(running=False, last=dict(at=time.time(), ok=r.returncode == 0))
                print(f"{time.strftime('%I:%M:%S %p')}  weekly brain review "
                      + ("done: http://localhost:8765/weekly" if r.returncode == 0 else
                         f"failed: {(r.stderr or '').strip().splitlines()[-1:] or ['no message']}"))
                if r.returncode != 0:
                    time.sleep(6 * 3600)                  # don't retry a failing review every 15 minutes
        except Exception:
            WEEKLY["running"] = False
            traceback.print_exc()
            time.sleep(6 * 3600)
        time.sleep(check_s)


def weekly_page():
    """The newest weekly brain review (data/weekly_review/), or a note saying when the first one comes."""
    d = HERE / "data" / "weekly_review"
    try:
        name = json.loads((d / "latest.json").read_text(encoding="utf-8"))["file"]
        return (d / Path(name).name).read_text(encoding="utf-8")
    except (FileNotFoundError, ValueError, KeyError, OSError):
        return ("<!doctype html><meta charset='utf-8'><body style='font:15px system-ui;background:#0f1216;color:#d8dde3;"
                "padding:20px'><h2>Weekly brain review</h2><p>No review yet. The first one is made on Monday from 00:30 "
                "(this PC's time) for the week just ended, while the terminal is running.</p></body>")


def all_open_trades():
    """Every bot's open trades across all coins, with live P&L (for the list under the chart)."""
    prices = {c: PaperBot.price(c) for c in C.ORDER}
    rows = []
    for k, b in BOTS.items():
        with b.lock:
            for p in b.open_with_pnl(prices):
                rows.append(dict(p, bot=k, bot_name=b.name, id=journal.trade_id(p),
                                 decimals=C.decimals(p["coin"]) if C.bucket(p["coin"]) else 2))
    rows.sort(key=lambda r: -r["entry_time"])
    return dict(rows=rows, prices=prices, now=int(time.time() * 1000))


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 = the browser keeps its connections open and reuses them, instead of opening a new one for each of
    # the page's ~190 requests a minute. Every reply must then say how long it is (Content-Length).
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True      # send each small reply at once (otherwise a kept-open connection waits ~40ms)

    def log_message(self, *a):          # keep the console quiet
        pass

    def send(self, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == "/":
                self.send(PAGE, "text/html; charset=utf-8")
            elif url.path == "/api/candles":
                tf = q.get("tf", ["15m"])[0]
                tail = int(q.get("tail", ["1000"])[0])
                with LOCK:
                    COIN[coin_arg(q)]["viewed"] = time.time()          # the coin on screen refreshes fastest
                    df = COIN[coin_arg(q)]["candles"].get(tf)
                since = q.get("since", [None])[0]                  # the page already has candles up to this time
                if df is not None and since is not None:
                    df = df[df["timestamp"] >= int(float(since))]
                rows = [] if df is None else df.tail(tail)[fc.COLUMNS].values.tolist()
                self.send(json.dumps(rows))
            elif url.path == "/api/summary":
                self.send(safe_json(summary(coin_arg(q), parse_ex(q))))
            elif url.path == "/api/coins":
                self.send(safe_json(coins_overview()))
            elif url.path == "/api/health":
                self.send(safe_json(health()))
            elif url.path == "/api/datacheck/run":
                rep_ = DATACHECK["report"]
                if not DATACHECK["running"] and (not rep_ or time.time() * 1000 - rep_["at"] > 60_000):
                    DATACHECK["asked"] = time.time()
                self.send(json.dumps({"ok": True}))
            elif url.path == "/api/backup/run":
                st = BACKUP["status"]
                if not BACKUP["running"] and (not st or time.time() * 1000 - st["at"] > 60_000):
                    BACKUP["asked"] = time.time()
                self.send(json.dumps({"ok": True}))
            elif url.path == "/api/open":
                self.send(safe_json(all_open_trades()))
            elif url.path == "/api/bots":
                q = parse_qs(url.query)
                cn = q["coin"][0] if q.get("coin", [""])[0] in C.COINS else None
                pick = q.get("bot", [None])[0]          # the tab that's open gets its checklist + activity
                self.send(safe_json({k: b.snapshot(cn, full=pick is None or pick == k) for k, b in BOTS.items()}))
            elif url.path == "/weekly":
                self.send(weekly_page(), "text/html; charset=utf-8")
            elif url.path == "/journal":
                self.send(journal.JOURNAL_PAGE, "text/html; charset=utf-8")
            elif url.path == "/api/journal":
                cn = q.get("coin", [""])[0]
                self.send(safe_json(journal_data(cn if cn in C.COINS else None)))
            elif url.path == "/api/trade":
                out = trade_detail(q.get("bot", [""])[0], q.get("id", [""])[0])
                if out is None:
                    self.send_error(404)
                else:
                    self.send(safe_json(out))
            elif url.path == "/api/liq":
                self.send(json.dumps(oi.liq_series(q.get("tf", ["15m"])[0], coin_arg(q))))
            elif url.path == "/api/funding":
                self.send(json.dumps(oi.funding_series(q.get("tf", ["15m"])[0], coin_arg(q))))
            elif url.path == "/api/futvol":
                self.send(json.dumps(oi.volume_series(q.get("tf", ["15m"])[0], coin_arg(q))))
            elif url.path == "/api/oi":
                tf = q.get("tf", ["15m"])[0]
                self.send(safe_json(dict(status=oi.summary(coin_arg(q)), rows=oi.series(tf, coin_arg(q)))))
            elif url.path == "/api/levels":
                self.send(safe_json(get_levels(coin_arg(q), q.get("range", ["1h"])[0], parse_ex(q))))
            elif url.path == "/api/heatmap":
                self.send(safe_json(get_heat(coin_arg(q), q.get("range", ["2h"])[0], parse_ex(q))))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as e:
            self.server_error(url.path, e)

    _errors_seen = set()

    def server_error(self, path, e):
        sig = (path, type(e).__name__, str(e)[:80])
        if sig not in Handler._errors_seen:             # print each distinct problem once, not every few seconds
            Handler._errors_seen.add(sig)
            print(f"{time.strftime('%I:%M:%S %p')}  terminal page: problem in {path} ({type(e).__name__}: {e})")
        try:
            body = json.dumps({"error": f"{type(e).__name__}: {e}"}).encode()
            self.close_connection = True                # half a reply may already be out: start the next one fresh
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass


def _do_POST(self):
    url = urlparse(self.path)
    try:
        bot = BOTS.get(parse_qs(url.query).get("id", ["b3"])[0])
        if url.path == "/api/bot/toggle" and bot:
            with bot.lock:
                bot.enabled = not bot.enabled
                bot.status = bot.paused_text() if not bot.enabled else ("in a trade" if bot.book.open else "watching")
                bot.save()
            self.send(json.dumps({"enabled": bot.enabled}))
        elif url.path == "/api/bot/reset" and bot:
            bot.reset()
            self.send(json.dumps({"ok": True}))
        elif url.path == "/api/coinalyze-key":
            length = int(self.headers.get("Content-Length", 0))
            key = json.loads(self.rfile.read(length) or b"{}").get("key", "").strip()
            if not key or len(key) > 200:
                self.send_error(400)
                return
            oi.save_key(key)
            self.send(json.dumps({"ok": True}))
        else:
            self.send_error(404)
    except Exception as e:
        self.server_error(url.path, e)


Handler.do_POST = _do_POST


class PhoneHandler(Handler):
    """The phone view's server (phone.py): it can only SHOW things. The phone page at /, the full terminal page at
    /terminal, the journal, and the read-only data addresses. Every action (pause/reset a bot, save a key, run a data
    check or backup) is refused, so nobody on the phone link can change anything."""

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send(phone.PHONE_PAGE, "text/html; charset=utf-8")
        elif path == "/terminal":
            self.send(PAGE, "text/html; charset=utf-8")
        elif path in phone.READ_ONLY_PATHS:
            Handler.do_GET(self)
        else:
            self.send_error(404)

    def do_POST(self):
        self.send_error(403, "view only")


def start_phone_server(main_port):
    """Second server for the phone view, on this PC only (127.0.0.1). Tailscale shares it with your own phone."""
    try:
        port = free_port(max(phone.PORT, main_port + 1))
        srv = ThreadingHTTPServer(("127.0.0.1", port), PhoneHandler)
    except (OSError, SystemExit) as e:
        print(f"  phone view: couldn't start ({e})")
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def free_port(start=8765):
    for port in range(start, start + 20):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit("No free port found for the terminal.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--exchange", default="coinbase", help="where candles come from")
    p.add_argument("--coins", default=",".join(C.ORDER), help="which coins to follow (default: BTC,ETH,SOL,ZEC)")
    p.add_argument("--days", type=int, default=None, help="override candle history (default: per timeframe)")
    p.add_argument("--every", type=float, default=5, help="seconds between SAVED BTC order book snapshots")
    p.add_argument("--band", type=float, default=2.0, help="record +/- this %% around price")
    p.add_argument("--depth", type=int, default=5000)
    p.add_argument("--wall", type=float, default=3.0, help="wall = this many times the typical bucket")
    p.add_argument("--book-exchanges", default="coinbase,kraken,bitstamp,gemini",
                   help="order books to combine (first one that lists a coin is its main price source)")
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()
    STATE["wall"] = args.wall
    wanted = [c.strip().upper() for c in args.coins.split(",") if c.strip().upper() in COIN] or ["BTC"]

    # candles: one worker per coin, each with its own connection
    for coin in wanted:
        try:
            ex_c = new_exchange(args.exchange)
        except ccxt.NetworkError as e:
            raise SystemExit(f"Couldn't reach {args.exchange} ({type(e).__name__}) - check your internet connection.")
        if ex_c.markets and C.COINS[coin]["symbol"] not in ex_c.markets:
            print(f"  {args.exchange} has no {C.COINS[coin]['symbol']} market - {coin} candles unavailable")
            with LOCK:
                COIN[coin]["loading"] = f"{args.exchange} doesn't list {C.COINS[coin]['symbol']}"
            continue
        threading.Thread(target=candle_worker, args=(ex_c, coin, args.days), daemon=True).start()
    print(f"Loading candle history for {', '.join(wanted)} in the background (BTC first-run download is quick if "
          f"you've run this before; new coins take a few minutes the first time)...")

    # order books: one worker per exchange, covering every coin that exchange lists
    book_ids = [e.strip() for e in args.book_exchanges.split(",") if e.strip()]
    for exid in book_ids:
        try:
            ex_b = new_exchange(exid)
        except Exception as e:
            print(f"  {exid}: couldn't connect ({type(e).__name__}) - skipping its order books")
            continue
        listed = [c for c in wanted if not ex_b.markets or C.COINS[c]["symbol"] in ex_b.markets]
        if not listed:
            continue
        for coin in listed:
            with LOCK:
                if COIN[coin]["primary"] is None:
                    COIN[coin]["primary"] = exid
        threading.Thread(target=book_worker, args=(ex_b, listed, args), daemon=True).start()
        print(f"  order books: {SHORT_NAMES.get(exid, ex_b.name)} ({', '.join(listed)})")
    threading.Thread(target=oi.worker, daemon=True).start()
    threading.Thread(target=data_check_worker, daemon=True).start()
    threading.Thread(target=backup_worker, daemon=True).start()
    threading.Thread(target=weekly_review_worker, daemon=True).start()
    BOTS.update(make_bots())
    threading.Thread(target=study_past, args=(BOTS,), daemon=True).start()
    for b in BOTS.values():
        threading.Thread(target=b.run, daemon=True).start()
        print(f"  {b.name} ({'/'.join(b.setups)}): {'ON' if b.enabled else 'paused'} - paper account ${b.book.equity:,.2f}, "
              f"risk {b.cfg['risk_pct']}% per trade, up to {b.cfg['max_open']} trades open across all coins (fake money)")

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True                         # Ctrl+C closes the terminal even with a page still connected
    url = f"http://localhost:{port}"
    print(f"\nTERMINAL RUNNING -> {url}")
    ph = start_phone_server(port)
    if ph:
        print(f"Phone view (view only) -> http://localhost:{ph.server_address[1]}   (from your phone: see PHONE.md)")
    print("Your browser should open by itself. If not, paste that address into it.")
    print("Leave this window open (it's also recording data). Close it or press Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        for coin in C.ORDER:
            for store in all_stores(coin).values():
                store.flush()
        print("Saved.")


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Crypto Terminal</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js"></script>
<script src="https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg:#05070d; --glass:rgba(12,16,26,.72); --glass-2:rgba(18,23,36,.82); --line:rgba(148,163,184,.10);
    --line-2:rgba(148,163,184,.18); --text:#e2e8f0; --dim:#7a8699; --faint:#4b5566;
    --up:#26d0a5; --down:#ff5b6b; --bid:rgba(38,208,165,.30); --ask:rgba(255,91,107,.30);
    --accent:#22d3ee; --accent-2:#a78bfa; --glow:0 0 0 1px rgba(34,211,238,.25), 0 0 18px rgba(34,211,238,.18);
    --mono:'JetBrains Mono', ui-monospace, SFMono-Regular, Consolas, monospace;
    --sans:'Inter', system-ui, -apple-system, Segoe UI, sans-serif;
  }
  * { box-sizing:border-box; }
  html, body { margin:0; min-height:100%; color:var(--text); background:var(--bg); font:12.5px/1.4 var(--sans); }
  html { scroll-behavior:smooth; }

  /* ---------- backdrop: drifting aurora + faint grid + vignette ---------- */
  #backdrop { position:fixed; inset:0; z-index:-1; overflow:hidden; background:radial-gradient(1200px 700px at 50% -10%, #0c1424 0%, var(--bg) 60%); }
  #backdrop .blob { position:absolute; width:55vmax; height:55vmax; border-radius:50%; filter:blur(90px); opacity:.33; mix-blend-mode:screen; }
  #backdrop .b1 { background:radial-gradient(circle, #0ea5e9 0%, transparent 65%); top:-20vmax; left:-12vmax; animation:drift1 38s ease-in-out infinite alternate; }
  #backdrop .b2 { background:radial-gradient(circle, #7c3aed 0%, transparent 65%); bottom:-26vmax; right:-14vmax; animation:drift2 46s ease-in-out infinite alternate; }
  #backdrop .b3 { background:radial-gradient(circle, #10b981 0%, transparent 65%); top:30%; left:40%; width:38vmax; height:38vmax; opacity:.16; animation:drift3 52s ease-in-out infinite alternate; }
  #backdrop .grid { position:absolute; inset:-2px; opacity:.5;
    background-image:linear-gradient(rgba(148,163,184,.045) 1px, transparent 1px), linear-gradient(90deg, rgba(148,163,184,.045) 1px, transparent 1px);
    background-size:44px 44px; mask-image:radial-gradient(ellipse at 50% 40%, #000 30%, transparent 85%); }
  #backdrop .vignette { position:absolute; inset:0; background:radial-gradient(ellipse at center, transparent 55%, rgba(0,0,0,.55) 100%); }
  @keyframes drift1 { to { transform:translate(18vmax, 10vmax) scale(1.15); } }
  @keyframes drift2 { to { transform:translate(-16vmax, -12vmax) scale(1.1); } }
  @keyframes drift3 { to { transform:translate(-20vmax, 8vmax) scale(.9); } }
  @media (prefers-reduced-motion: reduce) { #backdrop .blob { animation:none; } }

  /* ---------- layout (drag the thin gutters to resize; double-click a gutter to reset) ---------- */
  /* the terminal fills exactly one screen; the open-trades list sits below it (scroll down from any chart) */
  #app { display:grid; height:100vh; box-sizing:border-box; gap:0; padding:8px;
         grid-template-columns: minmax(0,1fr) 8px var(--side-w, 340px);
         grid-template-rows: 52px 8px minmax(0,1fr) 8px var(--heat-h, 26%);
         grid-template-areas: "top top top" ". . ." "chart vg side" "hg vg side" "heat vg side"; }
  body.no-heat #app { grid-template-rows: 52px 8px minmax(0,1fr); grid-template-areas: "top top top" ". . ." "chart vg side"; }
  body.no-side #app { grid-template-columns: minmax(0,1fr); grid-template-areas: "top" "." "chart" "hg" "heat"; }
  body.no-heat.no-side #app { grid-template-rows: 52px 8px minmax(0,1fr); grid-template-areas: "top" "." "chart"; }
  /* coin picker */
  #coindd > button { font:700 13px var(--sans); letter-spacing:.6px; padding:3px 10px; background:rgba(34,211,238,.08);
                     border-color:rgba(34,211,238,.35); }
  #coinmenu { min-width:270px; left:0; right:auto; }    /* opens to the right: the picker sits at the far left */
  #coinmenu .coin { display:grid; grid-template-columns:44px 1fr auto; gap:2px 10px; align-items:center; padding:7px 10px;
                    border-radius:8px; cursor:pointer; }
  #coinmenu .coin:hover, #coinmenu .coin.on { background:rgba(34,211,238,.08); }
  #coinmenu .coin b { font:700 12.5px var(--sans); } #coinmenu .coin .nm { color:var(--dim); font-size:11px; }
  #coinmenu .coin .px { font:600 12px var(--mono); text-align:right; } #coinmenu .coin .ch { font:500 10.5px var(--mono); text-align:right; }
  #coinmenu .coin .ot { grid-column:2 / -1; font-size:10.5px; color:#22d3ee; }
  #coinmenu .coin .ld { grid-column:2 / -1; font-size:10.5px; color:#fbbf24; }
  #opentradeslink { color:var(--dim); font:600 11px var(--sans); text-decoration:none; padding:4px 9px; border:1px solid var(--line-2);
                    border-radius:8px; white-space:nowrap; }
  #opentradeslink b { color:#22d3ee; } #opentradeslink:hover { border-color:rgba(34,211,238,.5); color:var(--text); }
  #coinnote { position:absolute; top:46px; left:50%; transform:translateX(-50%); z-index:6; padding:8px 14px; border-radius:10px;
              background:rgba(251,191,36,.12); border:1px solid rgba(251,191,36,.35); color:#fcd34d; font-size:12px; }
  /* open trades (below the terminal) */
  #opentrades { margin:0 8px 14px; padding:12px 14px 14px; position:relative; }
  #opentrades .hdr { padding:0 0 8px; }
  #otsum { color:var(--dim); font-size:11px; margin-left:10px; }
  #ottable { width:100%; border-collapse:collapse; font-size:12px; }
  #ottable th { text-align:left; color:var(--dim); font-weight:500; padding:5px 8px; border-bottom:1px solid var(--line-2); white-space:nowrap; }
  #ottable td { padding:6px 8px; border-bottom:1px solid var(--line); white-space:nowrap; font-family:var(--mono); font-size:11.5px; }
  #ottable td.t { font-family:var(--sans); }
  #ottable tr.row { cursor:pointer; } #ottable tr.row:hover td { background:rgba(34,211,238,.05); }
  #ottable tr.row.cur td:first-child { box-shadow:inset 2px 0 0 #22d3ee; }
  #ottable .coin { font:700 11px var(--sans); padding:1px 7px; border-radius:6px; background:rgba(148,163,184,.12); }
  #ottable a { color:var(--dim); text-decoration:none; } #ottable a:hover { color:#22d3ee; }
  .otempty { color:var(--dim); padding:16px 4px; }
  body.no-heat #heat, body.no-heat #hg, body.no-side #side, body.no-side #vg { display:none; }
  .gutter { position:relative; z-index:5; }
  #vg { grid-area:vg; cursor:col-resize; } #hg { grid-area:hg; cursor:row-resize; }
  .gutter::after { content:''; position:absolute; border-radius:2px; background:transparent; transition:background .15s, box-shadow .15s; }
  #vg::after { left:3px; width:2px; top:20%; bottom:20%; } #hg::after { top:3px; height:2px; left:20%; right:20%; }
  .gutter:hover::after, .gutter.drag::after { background:var(--accent); box-shadow:0 0 10px var(--accent); }
  body.dragging, body.dragging * { user-select:none; }
  .off { display:none !important; }
  .panel { position:relative; overflow:hidden; background:var(--glass); border:1px solid var(--line); border-radius:12px;
           backdrop-filter:blur(16px) saturate(140%); -webkit-backdrop-filter:blur(16px) saturate(140%);
           box-shadow:0 10px 30px rgba(0,0,0,.35), inset 0 1px 0 rgba(255,255,255,.04); }
  .panel::before { content:''; position:absolute; left:0; right:0; top:0; height:1px; pointer-events:none;
                   background:linear-gradient(90deg, transparent, rgba(34,211,238,.35), rgba(167,139,250,.35), transparent); }

  /* ---------- shared bits ---------- */
  .up { color:var(--up); } .down { color:var(--down); } .dim { color:var(--dim); }
  .num, #price, .lvl, .wall, #legend, #oilabel, #rsilabel { font-family:var(--mono); font-variant-numeric:tabular-nums; }
  .hdr { display:flex; align-items:center; gap:8px; padding:6px 10px; border-bottom:1px solid var(--line); min-height:34px; }
  .ttl { display:flex; align-items:center; gap:7px; font-size:10.5px; font-weight:600; letter-spacing:1.4px; text-transform:uppercase; color:var(--dim); white-space:nowrap; }
  .ttl::before { content:''; width:6px; height:6px; border-radius:2px; background:var(--accent); box-shadow:0 0 8px var(--accent); }
  .ttl.violet::before { background:var(--accent-2); box-shadow:0 0 8px var(--accent-2); }
  .ttl.green::before { background:var(--up); box-shadow:0 0 8px var(--up); }
  .seg { display:inline-flex; background:rgba(255,255,255,.03); border:1px solid var(--line); border-radius:8px; padding:2px; gap:2px; }
  .seg button { background:none; border:0; color:var(--dim); font:500 11px var(--mono); padding:3px 9px; border-radius:6px; cursor:pointer; }
  .seg button:hover { color:var(--text); }
  .seg button.on { color:#03141a; background:linear-gradient(135deg, var(--accent), #67e8f9); box-shadow:0 0 12px rgba(34,211,238,.35); }
  .x { background:none; border:0; color:var(--faint); cursor:pointer; font-size:15px; line-height:1; padding:2px 5px; border-radius:5px; margin-left:auto; }
  .x:hover { color:var(--down); background:rgba(255,91,107,.08); }
  .hint { font-size:10.5px; color:var(--faint); white-space:nowrap; }

  /* ---------- dropdowns ---------- */
  .dd { position:relative; display:inline-block; }
  #journalbtn { display:inline-flex; align-items:center; gap:6px; color:#03141a; background:linear-gradient(135deg, var(--accent), #a78bfa);
                border-radius:8px; padding:4px 11px; font:600 11.5px var(--sans); text-decoration:none; white-space:nowrap; }
  #journalbtn:hover { box-shadow:var(--glow); filter:brightness(1.08); }
  .dd > button { display:inline-flex; align-items:center; gap:6px; background:rgba(255,255,255,.03); color:var(--text);
                 border:1px solid var(--line-2); border-radius:8px; padding:4px 10px; font:500 11.5px var(--sans); cursor:pointer; white-space:nowrap; }
  .dd > button:hover, .dd.open > button { border-color:rgba(34,211,238,.5); box-shadow:var(--glow); }
  .dd .menu { display:none; position:absolute; top:calc(100% + 6px); right:0; z-index:60; min-width:200px; padding:6px;
              background:rgba(14,19,30,.96); backdrop-filter:blur(18px); border:1px solid var(--line-2); border-radius:10px;
              box-shadow:0 18px 40px rgba(0,0,0,.6); }
  .dd .menu.left { right:auto; left:0; }
  .dd.open .menu { display:block; }
  .dd .menu label { display:flex; align-items:center; gap:9px; padding:6px 9px; border-radius:7px; font-size:12px; cursor:pointer; white-space:nowrap; }
  .dd .menu label:hover { background:rgba(255,255,255,.05); }
  .dd .menu input { accent-color:var(--accent); }
  .dd .menu .sec { font-size:9.5px; letter-spacing:1.3px; text-transform:uppercase; color:var(--faint); padding:6px 9px 2px; }
  .dd .menu .row { display:flex; gap:6px; padding:6px 9px 3px; border-top:1px solid var(--line); margin-top:4px; }
  .dd .menu .row button { background:none; color:var(--dim); border:1px solid var(--line-2); border-radius:6px; font:11px var(--sans); padding:2px 8px; cursor:pointer; }
  .dd .menu .row button:hover { color:var(--text); }
  .dd .menu .sw { display:inline-block; width:14px; border-top-style:solid; }

  /* ---------- top bar ---------- */
  #top { grid-area:top; display:flex; align-items:center; gap:18px; padding:0 14px; overflow:visible; z-index:10; white-space:nowrap; }
  #brand { display:flex; align-items:center; gap:9px; font-weight:700; letter-spacing:.4px; }
  #brand .logo { width:26px; height:26px; border-radius:8px; display:grid; place-items:center; font:700 14px var(--mono); color:#03141a;
                 background:conic-gradient(from 210deg, var(--accent), var(--accent-2), #34d399, var(--accent)); box-shadow:0 0 16px rgba(34,211,238,.45); }
  #brand .name { font-size:13px; } #brand .name b { background:linear-gradient(90deg, var(--accent), var(--accent-2)); -webkit-background-clip:text; background-clip:text; color:transparent; }
  .vsep { width:1px; height:26px; background:var(--line-2); }
  #price { font-size:21px; font-weight:700; letter-spacing:-.3px; transition:color .3s; }
  #price.tickup { color:var(--up); text-shadow:0 0 14px rgba(38,208,165,.45); } #price.tickdown { color:var(--down); text-shadow:0 0 14px rgba(255,91,107,.45); }
  .chip { display:inline-flex; align-items:center; gap:6px; padding:3px 9px; border-radius:999px; border:1px solid var(--line-2); font-size:11px; background:rgba(255,255,255,.025); }
  #chg.up { border-color:rgba(38,208,165,.35); background:rgba(38,208,165,.08); } #chg.down { border-color:rgba(255,91,107,.35); background:rgba(255,91,107,.08); }
  #sess::before { content:''; width:6px; height:6px; border-radius:50%; background:var(--accent-2); box-shadow:0 0 8px var(--accent-2); }
  .spacer { margin-left:auto; }
  .lbl { font-size:9.5px; letter-spacing:1.3px; text-transform:uppercase; color:var(--faint); }
  #status { display:inline-flex; align-items:center; gap:7px; font-size:11px; color:var(--dim); }
  #status .dot { width:8px; height:8px; border-radius:50%; background:var(--down); box-shadow:0 0 0 0 rgba(255,91,107,.6); }
  #status.live { color:var(--text); }
  #status { cursor:pointer; padding:3px 6px; border-radius:8px; } #status:hover { background:rgba(255,255,255,.04); }
  #healthmenu { width:min(900px, calc(100vw - 40px)); padding:10px 12px; white-space:normal; }
  #healthmenu td, #healthmenu th, #healthmenu .note { white-space:normal; }
  #healthmenu table { width:100%; border-collapse:collapse; font-size:11px; }
  #healthmenu th { text-align:left; color:var(--dim); font-weight:500; padding:3px 6px; border-bottom:1px solid var(--line-2); }
  #healthmenu td { padding:4px 6px; border-bottom:1px solid var(--line); vertical-align:top; font-family:var(--mono); font-size:10.5px; }
  #healthmenu td.c { font:700 11px var(--sans); }
  #healthmenu .g::before, #healthmenu .y::before, #healthmenu .r::before { content:'● '; }
  #healthmenu .g::before { color:var(--up); } #healthmenu .y::before { color:#fbbf24; } #healthmenu .r::before { color:var(--down); }
  #healthmenu .note { color:var(--dim); font:11px var(--sans); margin-top:8px; line-height:1.5; }
  #status.dcwarn #stxt { color:#fcd34d; } #status.dcbad #stxt { color:#ff8a80; }
  #dcbox { margin-top:10px; padding-top:8px; border-top:1px solid var(--line-2); font:11px var(--sans); }
  #dcbox .dch { display:flex; align-items:center; gap:10px; margin-bottom:5px; }
  #dcbox .dch b { font-weight:700; color:var(--text); } #dcbox .dch .dim { color:var(--dim); }
  #dcbox button { margin-left:auto; font:600 10.5px var(--sans); color:var(--text); background:rgba(255,255,255,.05);
                  border:1px solid var(--line-2); border-radius:7px; padding:3px 9px; cursor:pointer; }
  #dcbox button:disabled { opacity:.5; cursor:default; }
  #dcbox .dci { display:grid; grid-template-columns:62px 40px 84px 1fr; gap:6px; padding:2px 0; line-height:1.4; }
  #dcbox .dci .lv { font-weight:700; } #dcbox .dci.bad .lv { color:var(--down); } #dcbox .dci.warn .lv { color:#fbbf24; }
  #dcbox .dci.info { color:var(--dim); } #dcbox .dci.info .lv { color:var(--dim); }
  #dcbox .dcl { max-height:190px; overflow:auto; }
  #bkbox { margin-top:8px; padding-top:8px; border-top:1px solid var(--line-2); font:11px var(--sans); display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  #bkbox b { font-weight:700; color:var(--text); } #bkbox .dim { color:var(--dim); }
  #bkbox button { margin-left:auto; font:600 10.5px var(--sans); color:var(--text); background:rgba(255,255,255,.05);
    border:1px solid var(--line-2); border-radius:5px; padding:3px 9px; cursor:pointer; }
  #bkbox button:disabled { opacity:.5; cursor:default; }
  #botact { padding:0 6px 4px; max-height:150px; overflow-y:auto; }
  .act { display:grid; grid-template-columns:52px 34px 1fr; gap:6px; padding:2px 2px; font-size:10.5px; line-height:1.4; }
  .act .tm { color:var(--dim); font-family:var(--mono); } .act .cn { font-weight:700; }
  .act.open .tx { color:#67e8f9; } .act.close .tx { color:var(--text); } .act.skip .tx, .act.miss .tx { color:#fbbf24; } .act.manage .tx { color:#c4b5fd; }
  #status.live .dot { background:var(--up); animation:pulse 2s infinite; }
  @keyframes pulse { 0% { box-shadow:0 0 0 0 rgba(38,208,165,.55); } 70% { box-shadow:0 0 0 7px rgba(38,208,165,0); } 100% { box-shadow:0 0 0 0 rgba(38,208,165,0); } }
  @media (max-width: 1450px) { #top { gap:11px; } #top .lbl, #brand .name { display:none; } #price { font-size:18px; } }
  @media (max-height: 860px) { .sub { min-height:42px; } #chart { min-height:140px; } }

  /* ---------- chart area ---------- */
  #chartwrap { grid-area:chart; display:flex; flex-direction:column; }
  #tfbar .sess { display:flex; gap:10px; font-size:11px; margin-left:6px; }
  #tfbar .sess span { display:inline-flex; align-items:center; gap:5px; }
  #tfbar .sess i { display:inline-block; width:14px; border-top:2px dashed; }
  #tfbar .legend { display:flex; align-items:center; gap:8px; margin-left:auto; font-size:11px; }
  #chart { flex:5 1 0; min-height:180px; position:relative; }
  #legend { position:absolute; left:12px; top:8px; z-index:3; font-size:11.5px; pointer-events:none;
            background:rgba(8,11,18,.66); border:1px solid var(--line); padding:4px 9px; border-radius:8px; backdrop-filter:blur(6px); }
  #legend:empty { display:none; }
  #legend b { color:var(--text); font-weight:600; margin-right:4px; } #legend .k { color:var(--faint); margin-left:9px; }
  .sub { flex:1 1 0; min-height:50px; max-height:140px; border-top:1px solid var(--line); position:relative; }
  .sublabel { position:absolute; left:10px; top:4px; z-index:3; font-size:10.5px; color:var(--dim); pointer-events:none; display:flex; gap:8px; align-items:center;
              background:rgba(8,11,18,.72); border:1px solid var(--line); border-radius:6px; padding:1px 7px; backdrop-filter:blur(4px); }
  .sublabel .tag { font:600 9.5px var(--sans); letter-spacing:1.2px; color:var(--faint); text-transform:uppercase; }
  .sub .x { position:absolute; right:98px; top:3px; z-index:3; margin:0; }
  #oisetup { position:absolute; inset:0; z-index:4; background:rgba(8,11,18,.92); display:flex; flex-direction:column;
             justify-content:center; align-items:center; gap:8px; font-size:12px; text-align:center; padding:0 20px; }
  #oisetup input { width:360px; background:rgba(0,0,0,.4); color:var(--text); border:1px solid var(--line-2); border-radius:8px; padding:6px 10px; font:12px var(--mono); }
  #oisetup input:focus { outline:none; border-color:var(--accent); box-shadow:var(--glow); }
  #oisetup button { background:linear-gradient(135deg, var(--accent), #67e8f9); color:#03141a; border:0; border-radius:8px; padding:6px 14px; font:600 12px var(--sans); cursor:pointer; }
  #oisetup a { color:var(--accent); }

  /* ---------- heatmap ---------- */
  #heat { grid-area:heat; display:flex; flex-direction:column; }
  #heatnote { font-size:11px; color:var(--dim); overflow:hidden; text-overflow:ellipsis; }
  #heatplot { flex:1; min-height:0; }

  /* ---------- paper bot ---------- */
  #botsec { border-bottom:1px solid var(--line); }
  #bottabs { display:flex; flex-wrap:wrap; row-gap:3px; } #bottabs button { font-size:10px; padding:3px 7px; } #bottabs em { font-style:normal; opacity:.75; margin-left:3px; }
  #botstatus { font-size:10.5px; color:var(--dim); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #botstatus.on::before { content:'●'; color:var(--up); margin-right:5px; } #botstatus.off::before { content:'●'; color:var(--faint); margin-right:5px; }
  .tbtn { background:rgba(255,255,255,.03); color:var(--text); border:1px solid var(--line-2); border-radius:6px; padding:1px 8px; font:500 10.5px var(--sans); cursor:pointer; }
  .tbtn:hover { border-color:rgba(34,211,238,.5); }
  #botrange { font:700 11px var(--sans); color:#fbbf24; background:rgba(251,191,36,.16); border-radius:5px; padding:0 6px; margin-left:6px; letter-spacing:0; }
  #botrange:empty { display:none; }
  #botchk_hdr > span { white-space:nowrap; }
  #botchk_hdr { cursor:pointer; user-select:none; } #botchk_hdr:hover { color:var(--text); }
  #botchk_hdr .car { display:inline-block; width:10px; transition:transform .12s; } #botchk_hdr.open .car { transform:rotate(90deg); }
  #botpick { width:100%; background:rgba(255,255,255,.04); color:var(--text); border:1px solid var(--line-2); border-radius:6px; padding:3px 6px;
             font:600 11px var(--sans); margin:2px 0 4px; }
  #botcheck { padding:0 8px 4px; max-height:300px; overflow-y:auto; }
  .cki { display:grid; grid-template-columns:14px 1fr; gap:0 6px; padding:2px 0; font-size:10.5px; line-height:1.4; }
  .cki b { font-weight:700; } .cki .ok { color:var(--up); } .cki .no { color:var(--down); } .cki .wait { color:var(--faint); }
  .cki span { color:var(--text); } .cki em { grid-column:2; font-style:normal; color:var(--dim); font-family:var(--mono); font-size:10px; }
  #botkpi { display:grid; grid-template-columns:repeat(5,1fr); gap:6px; padding:8px 10px 4px; }
  #botkpi div { background:rgba(255,255,255,.025); border:1px solid var(--line); border-radius:8px; padding:5px 7px; }
  #botkpi b { display:block; font:600 12px var(--mono); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; } #botkpi i { font-style:normal; font-size:9.5px; color:var(--faint); letter-spacing:.5px; text-transform:uppercase; }
  #botopen, #botlog { padding:2px 8px 6px; font:11px var(--mono); }
  .brow { display:grid; grid-template-columns: 54px 72px 1fr 62px; gap:6px; align-items:center; padding:3px 6px; border-radius:6px; }
  .brow:hover { background:rgba(255,255,255,.04); }
  .brow.pos { background:rgba(34,211,238,.06); border:1px solid rgba(34,211,238,.18); margin-bottom:3px; }
  .bdet { grid-column:1 / -1; font-size:10.5px; color:var(--dim); }
  .bsub { font:600 9.5px var(--sans); letter-spacing:1.2px; color:var(--faint); text-transform:uppercase; padding:6px 8px 2px; display:flex; justify-content:space-between; }
  .bsub a { color:var(--faint); cursor:pointer; text-decoration:none; letter-spacing:0; text-transform:none; font-weight:500; } .bsub a:hover { color:var(--down); }

  /* ---------- side: walls + order book ---------- */
  #side { grid-area:side; display:flex; flex-direction:column; }
  #wallsec { border-bottom:1px solid var(--line); }
  #wallbar { padding:6px 10px 0; }
  #wallnote { padding:6px 12px 2px; font-size:10.5px; color:var(--faint); min-height:18px; }
  #walls { padding:2px 6px 8px; }
  .wall { display:grid; grid-template-columns: 40px 1fr 78px 58px; align-items:center; padding:5px 8px; margin:2px 0; border-radius:7px; font-size:12px;
          background:rgba(255,255,255,.02); border:1px solid transparent; }
  .wall.bid { border-left:2px solid var(--up); } .wall.ask { border-left:2px solid var(--down); }
  .wall .side { font:600 10px var(--sans); letter-spacing:1px; }
  #bookex { display:flex; flex-wrap:wrap; gap:6px; font:500 10px var(--sans); letter-spacing:0; text-transform:none; }
  #ladder { flex:1; overflow-y:auto; padding:4px 0 8px; scrollbar-width:thin; scrollbar-color:#1e293b transparent; }
  .lvl { position:relative; display:grid; grid-template-columns: 78px 1fr 58px; align-items:center; padding:0 12px; height:17px; font-size:11.5px; }
  .lvl:hover { background:rgba(255,255,255,.04); }
  .lvl .bar { height:11px; border-radius:3px; }
  .lvl.bid .bar { background:linear-gradient(90deg, rgba(38,208,165,.12), var(--bid)); }
  .lvl.ask .bar { background:linear-gradient(90deg, rgba(255,91,107,.12), var(--ask)); }
  .lvl.wall.bid .bar { background:linear-gradient(90deg, rgba(38,208,165,.35), var(--up)); box-shadow:0 0 10px rgba(38,208,165,.4); }
  .lvl.wall.ask .bar { background:linear-gradient(90deg, rgba(255,91,107,.35), var(--down)); box-shadow:0 0 10px rgba(255,91,107,.4); }
  .lvl.bid > span:first-child { color:#9ee9d4; } .lvl.ask > span:first-child { color:#ffb3ba; }
  .lvl.mid { height:24px; margin:3px 0; color:var(--accent); font-weight:700; font-size:12.5px;
             background:linear-gradient(90deg, rgba(34,211,238,.10), transparent); border-top:1px solid rgba(34,211,238,.25); border-bottom:1px solid rgba(34,211,238,.25); }
  .r { text-align:right; }
</style>
</head>
<body>
  <div id="backdrop"><div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div><div class="grid"></div><div class="vignette"></div></div>

  <div id="app">
  <div id="top" class="panel">
    <div id="brand"><div class="logo">◆</div><div class="name">CRYPTO <b>TERMINAL</b></div></div>
    <div class="vsep"></div>
    <span id="price">--</span>
    <span id="chg" class="chip num">24h --</span>
    <span id="sess" class="chip">session --</span>
    <span class="spacer"></span>
    <span class="lbl">Order books</span>
    <span class="dd" id="exdd"><button id="exbtn">All exchanges ▾</button><div class="menu" id="exmenu"></div></span>
    <a id="opentradeslink" href="#opentrades" title="every open trade, all coins - it's below the terminal">Open trades <b id="otcount">0</b> ↓</a>
    <a id="journalbtn" href="/journal" target="_blank" rel="noopener" title="every trade, click for the full story (opens a new tab)">Trade journal ↗</a>
    <span class="lbl">View</span>
    <span class="dd" id="panelsdd"><button id="panelsbtn">Panels ▾</button><div class="menu" id="panelsmenu"></div></span>
    <div class="vsep"></div>
    <span class="dd" id="healthdd"><span id="status" title="click for data health: how fresh every source is, per coin"><span class="dot"></span><span id="stxt">connecting...</span></span><div class="menu" id="healthmenu"></div></span>
  </div>

  <div id="chartwrap" class="panel">
    <div id="tfbar" class="hdr">
      <span class="dd" id="coindd"><button id="coinbtn" title="pick the coin: chart, order books, heatmap and futures data all switch">BTC / USD ▾</button><div class="menu" id="coinmenu"></div></span>
      <span class="seg">
        <button data-tf="1m">1m</button><button data-tf="5m">5m</button><button data-tf="15m">15m</button>
        <button data-tf="30m">30m</button><button data-tf="1h">1h</button><button data-tf="4h">4h</button>
        <button data-tf="1d">1D</button><button data-tf="1w">1W</button>
      </span>
      <span class="sess"><span style="color:#f2c94c"><i></i>Asia</span><span style="color:#56ccf2"><i></i>London</span>
        <span style="color:#c084fc"><i></i>New York</span><span class="dim">session H/L</span></span>
      <span class="legend"><span class="dim">order lines</span>
        <span class="dd" id="linesdd"><button id="linesbtn">lines ▾</button><div class="menu" id="linesmenu"></div></span></span>
    </div>
    <div id="chart"><div id="legend"></div><div id="coinnote" class="off"></div></div>
    <div id="rsi" class="sub"><span id="rsilabel" class="sublabel"><span class="tag">RSI 14</span><span id="rsival"></span></span>
      <button class="x" data-close="rsi" title="close">×</button></div>
    <div id="delta" class="sub"><span class="sublabel"><span class="tag">Buy/sell delta</span><span id="deltaval"></span></span>
      <button class="x" data-close="delta" title="close">×</button></div>
    <div id="oi" class="sub">
      <span id="oilabel" class="sublabel"><span class="tag">Open interest</span><span id="oival" style="color:var(--text)"></span>
        <span id="oichg"></span><span id="oimk"></span></span>
      <button class="x" data-close="oi" title="close">×</button>
      <div id="oisetup" class="off">
        <div id="oimsg">Open interest needs a free Coinalyze API key.</div>
        <div class="dim">Sign up at <a href="https://coinalyze.net" target="_blank" rel="noopener">coinalyze.net</a>,
          open the API section of your account, copy your key and paste it here:</div>
        <div><input id="oikey" placeholder="paste your Coinalyze API key" autocomplete="off"> <button id="oisave">Save</button></div>
      </div>
    </div>
    <div id="funding" class="sub"><span class="sublabel"><span class="tag">Funding</span><span id="fundval"></span></span>
      <button class="x" data-close="funding" title="close">×</button></div>
    <div id="liq" class="sub"><span class="sublabel"><span class="tag">Liquidations</span><span id="liqval"></span></span>
      <button class="x" data-close="liq" title="close">×</button></div>
  </div>

  <div id="vg" class="gutter" title="drag to resize · double-click to reset"></div>
  <div id="hg" class="gutter" title="drag to resize · double-click to reset"></div>

  <div id="heat" class="panel">
    <div id="heatbar" class="hdr">
      <span class="ttl violet">Liquidity heatmap</span>
      <span class="seg"><button data-r="2h">2H</button><button data-r="1d">1D</button><button data-r="1w">1W</button><button data-r="1m">1M</button></span>
      <span id="heatnote"></span>
      <span class="hint" style="margin-left:auto">scroll zoom · drag move · double-click reset</span>
      <button class="x" data-close="heat" title="close" style="margin-left:6px">×</button>
    </div>
    <div id="heatplot"></div>
  </div>

  <div id="side" class="panel">
    <div id="botsec">
      <div class="hdr"><span class="ttl violet">Paper bots</span>
        <button class="x" data-close="bot" title="close" style="margin-left:auto">×</button></div>
      <div style="padding:6px 10px 0"><span class="seg" id="bottabs"><button data-b="b3" title="Your strategy: reaction reversals + trend continuation (the control group)">Project <em id="bt_b3"></em></button><button data-b="b4" title="Project + Smart Exits: same entries, moves stop/target with 15m RSI, 1h/4h closes, delta and liquidity levels">Smart Exits <em id="bt_b4"></em></button><button data-b="b5" title="Project + Breakeven: same entries, stop to breakeven once in profit">Breakeven <em id="bt_b5"></em></button><button data-b="b6" title="Project + Trendlines: needs a 1h/4h trendline bounce or breakout">Trendlines <em id="bt_b6"></em></button><button data-b="b7" title="Project + Floors/Ceilings: only after a reaction at a 4h/daily floor or ceiling">Floors/Ceilings <em id="bt_b7"></em></button><button data-b="b8" title="Project + Learned Filter: same entries; its brain uses past taken + skipped setups to decide whether, where and how to enter and exit">Learned Filter <em id="bt_b8"></em></button><button data-b="b9" title="Project + AMD: Project's trade, entered only after a stop hunt (manipulation) and the turn (distribution); re-enters once after a hunted stop">AMD <em id="bt_b9"></em></button><button data-b="b2" title="VWAP mean reversion">VWAP Reversion <em id="bt_b2"></em></button></span></div>
      <div style="display:flex;align-items:center;gap:8px;padding:6px 10px 0"><span id="botstrat" style="font:600 10.5px var(--sans);color:var(--text);white-space:nowrap"></span><span id="botstatus" class="off">starting</span>
        <button class="tbtn" id="bottoggle" style="margin-left:auto">pause</button></div>
      <div id="botkpi"><div><i>equity</i><b id="bk_eq">--</b></div><div title="open trades at the live price, after the exit fee"><i>open P&amp;L</i><b id="bk_open">--</b></div><div><i>today</i><b id="bk_day">--</b></div>
        <div><i>win rate</i><b id="bk_wr">--</b></div><div><i>trades</i><b id="bk_n">--</b></div></div>
      <div id="botopen"></div>
      <div class="bsub" id="botchk_hdr" title="what this bot is looking for right now (as of the last 5m candle close)"><span><span class="car">▸</span> Looking for a trade<span id="botrange"></span></span><span id="botchk_when" style="letter-spacing:0;text-transform:none;font-weight:500"></span></div>
      <div id="botcheck"></div>
      <div class="bsub"><span>Activity · all coins</span><span style="letter-spacing:0;text-transform:none;font-weight:500">entries, exits, skipped signals</span></div>
      <div id="botact"></div>
      <div class="bsub"><a href="/journal" target="_blank" style="text-transform:none;letter-spacing:0">every trade, full activity + bot comparison → Trade journal</a><a id="botreset" title="start the fake account over at $10,000">reset account</a></div>
    </div>
    <div id="wallsec" style="display:flex;flex-direction:column">
      <div class="hdr"><span class="ttl green">Walls</span><button class="x" data-close="walls" title="close">×</button></div>
      <div id="wallbar"><span class="seg">
        <button data-w="now">NOW</button><button data-w="1h">1H</button><button data-w="4h">4H</button>
        <button data-w="1d">1D</button><button data-w="1w">1W</button></span></div>
      <div id="wallnote"></div>
      <div id="walls"><div class="dim" style="padding:3px 10px">waiting for data...</div></div>
    </div>
    <div id="booksec" style="display:flex;flex-direction:column;flex:1;min-height:0">
      <div class="hdr"><span class="ttl">Order book <span class="dim" style="letter-spacing:0">±0.8%</span></span>
        <span id="bookex"></span><button class="x" data-close="book" title="close">×</button></div>
      <div id="ladder"></div>
    </div>
  </div>
  </div>

  <div id="opentrades" class="panel">
    <div class="hdr"><span class="ttl violet">Open trades · all coins</span><span id="otsum"></span>
      <span class="hint" style="margin-left:auto">click a trade to jump to its chart · <a href="#app" style="color:inherit">back to top ↑</a></span></div>
    <div style="overflow-x:auto"><table id="ottable"></table></div>
  </div>

<script>
const OFF = 0;   // chart times stay in true UTC; labels are converted per date (correct across daylight saving)
const $ = id => document.getElementById(id);
async function getJSON(url) {          // fetch + clear error if the terminal reports a problem
  const r = await fetch(url);
  const d = await r.json();
  if (!r.ok) throw new Error(d && d.error ? d.error : 'HTTP ' + r.status);
  return d;
}
const money = (n, d = 2) => '$' + Number(n).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
let tf = localStorage.getItem('tf') || '15m';
const COINS = ['BTC', 'ETH', 'SOL', 'ZEC'];
let coin = localStorage.getItem('coin');
if (!COINS.includes(coin)) coin = 'BTC';
let DEC = coin === 'BTC' ? 0 : 2;                 // decimals for this coin's prices (from the server once known)
const cq = () => '&coin=' + coin;                 // every data request says which coin it's for
const px = (n, d = DEC) => money(n, d);           // a price in this coin's precision
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const dailyTf = () => tf === '1d' || tf === '1w';
function clock(d) { let h = d.getHours(); const ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12; return `${h}:${String(d.getMinutes()).padStart(2, '0')} ${ap}`; }
function fmtTime(t) {          // full date + local time (daily/weekly candles: just the candle's date)
  const d = new Date(t * 1000);
  if (dailyTf()) return `${DAYS[d.getUTCDay()]} ${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()} '${String(d.getUTCFullYear()).slice(2)}`;
  return `${DAYS[d.getDay()]} ${MONTHS[d.getMonth()]} ${d.getDate()} '${String(d.getFullYear()).slice(2)}  ${clock(d)}`;
}
function fmtTick(t, type) {    // time-axis labels in your local time
  const d = new Date(t * 1000);
  if (dailyTf()) return type === 0 ? String(d.getUTCFullYear()) : type === 1 ? MONTHS[d.getUTCMonth()] : String(d.getUTCDate());
  if (d.getHours() === 0 && d.getMinutes() === 0) return `${MONTHS[d.getMonth()]} ${d.getDate()}`;
  if (type <= 2) return `${MONTHS[d.getMonth()]} ${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:00`;
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

// ---------- candle chart ----------
const CHART_LAYOUT = { background: { type: 'solid', color: 'transparent' }, textColor: '#8b97ab',
                       fontFamily: "'JetBrains Mono', ui-monospace, Consolas, monospace", fontSize: 11 };
const SUB_LAYOUT = { ...CHART_LAYOUT, attributionLogo: false };   // TradingView credit stays on the main chart
const UP = '#26d0a5', DOWN = '#ff5b6b';
const chart = LightweightCharts.createChart($('chart'), {
  autoSize: true,
  layout: CHART_LAYOUT,
  grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.05)' } },
  rightPriceScale: { borderColor: 'rgba(148,163,184,.12)', minimumWidth: 90 },
  timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true, secondsVisible: false, visible: false, tickMarkFormatter: fmtTick },
  crosshair: { mode: 0 },
  localization: { timeFormatter: t => fmtTime(t) },
});
const candles = chart.addCandlestickSeries({ upColor: UP, downColor: DOWN, borderVisible: false, wickUpColor: UP, wickDownColor: DOWN });
function applyPrecision() {
  const p = Math.max(DEC, 2);
  candles.applyOptions({ priceFormat: { type: 'price', precision: p, minMove: 1 / 10 ** p } });
}
applyPrecision();
const vol = chart.addHistogramSeries({ priceFormat: { type: 'volume' }, priceScaleId: '' });
vol.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });

// ---------- indicator panels under the chart (all built the same way, all kept in sync) ----------
function makeSub(id, priceFormatter, margins = { top: 0.15, bottom: 0.08 }) {
  return LightweightCharts.createChart($(id), {
    autoSize: true, layout: SUB_LAYOUT,
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { visible: false } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)', minimumWidth: 90, scaleMargins: margins },
    timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true, secondsVisible: false, tickMarkFormatter: fmtTick },
    crosshair: { mode: 0 },
    localization: priceFormatter ? { timeFormatter: t => fmtTime(t), priceFormatter } : { timeFormatter: t => fmtTime(t) },
  });
}
const compactUsd = v => { const a = Math.abs(v), sg = v < 0 ? '-' : '';
  return a >= 1e9 ? `${sg}$${(a / 1e9).toFixed(2)}B` : a >= 1e6 ? `${sg}$${(a / 1e6).toFixed(1)}M` : a >= 1e3 ? `${sg}$${(a / 1e3).toFixed(0)}K` : `${sg}$${a.toFixed(0)}`; };
const compactBtc = v => { const a = Math.abs(v), sg = v < 0 ? '-' : v > 0 ? '+' : '';
  return a >= 1e9 ? `${sg}${(a / 1e9).toFixed(2)}B` : a >= 1e6 ? `${sg}${(a / 1e6).toFixed(1)}M` : a >= 1e3 ? `${sg}${(a / 1e3).toFixed(1)}K` : `${sg}${a.toFixed(1)}`; };

// RSI (14, standard Wilder smoothing)
const rsiChart = makeSub('rsi', null, { top: 0.25, bottom: 0.08 });
const rsiLine = rsiChart.addLineSeries({ color: '#a78bfa', lineWidth: 1.5, priceLineVisible: false,
  autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) });
[70, 30].forEach(v => rsiLine.createPriceLine({ price: v, color: 'rgba(148,163,184,.45)', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: '' }));

// Buy/sell delta (futures, in coins): bars = buyers minus sellers per candle, line = running total (CVD)
const deltaChart = makeSub('delta', compactBtc, { top: 0.35, bottom: 0.04 });
const deltaHist = deltaChart.addHistogramSeries({ priceLineVisible: false, lastValueVisible: false });
const cvdLine = deltaChart.addLineSeries({ color: '#22d3ee', lineWidth: 1.5, priceLineVisible: false, priceScaleId: 'cvd',
                                           lastValueVisible: false, crosshairMarkerVisible: false });
deltaChart.priceScale('cvd').applyOptions({ visible: false, scaleMargins: { top: 0.35, bottom: 0.08 } });

// Open interest (total USD across the coin's big perpetual markets)
const fmtB = v => v >= 1e9 ? '$' + (v / 1e9).toFixed(2) + 'B' : '$' + (v / 1e6).toFixed(v >= 1e8 ? 0 : 1) + 'M';
const oiChart = makeSub('oi', fmtB, { top: 0.35, bottom: 0.08 });
const oiLine = oiChart.addAreaSeries({ lineColor: '#fbbf24', topColor: 'rgba(251,191,36,0.22)', bottomColor: 'rgba(251,191,36,0.01)',
                                       lineWidth: 1.5, priceLineVisible: false });

// Funding rate (% per 8h, open-interest-weighted average)
const fmtPct = v => (v >= 0 ? '+' : '') + v.toFixed(4) + '%';
const fundChart = makeSub('funding', fmtPct, { top: 0.35, bottom: 0.08 });
const fundHist = fundChart.addHistogramSeries({ priceLineVisible: false, lastValueVisible: true });
fundHist.createPriceLine({ price: 0, color: 'rgba(148,163,184,.35)', lineWidth: 1, lineStyle: 2, axisLabelVisible: false, title: '' });

// Liquidations (USD): shorts squeezed = green bars up, longs liquidated = red bars down
const liqChart = makeSub('liq', compactUsd, { top: 0.35, bottom: 0.06 });
const liqShort = liqChart.addHistogramSeries({ color: 'rgba(38,208,165,.8)', priceLineVisible: false, lastValueVisible: false });
const liqLong = liqChart.addHistogramSeries({ color: 'rgba(255,91,107,.8)', priceLineVisible: false, lastValueVisible: false });
liqShort.createPriceLine({ price: 0, color: 'rgba(148,163,184,.25)', lineWidth: 1, lineStyle: 0, axisLabelVisible: false, title: '' });

// ---------- keep the main chart and the panels under it scrolling/zooming together ----------
const PANES = [
  { id: 'rsi', chart: rsiChart, series: rsiLine }, { id: 'delta', chart: deltaChart, series: deltaHist },
  { id: 'oi', chart: oiChart, series: oiLine }, { id: 'funding', chart: fundChart, series: fundHist },
  { id: 'liq', chart: liqChart, series: liqShort },
];
const ALL_CHARTS = [chart, ...PANES.map(p => p.chart)];
// The main chart leads. A panel only drives the others while your mouse is on it, so a panel
// redrawing itself (new data, being shown again) can never drag the main chart somewhere else.
let syncing = false, activeChart = chart;
[['chart', chart], ...PANES.map(p => [p.id, p.chart])].forEach(([id, c]) => {
  ['mouseenter', 'pointerdown', 'wheel'].forEach(ev => $(id).addEventListener(ev, () => { activeChart = c; }, { passive: true }));
  $(id).addEventListener('mouseleave', () => { activeChart = chart; });
});
const sameRange = (a, b) => a && b && Math.abs(a.from - b.from) < 1e-6 && Math.abs(a.to - b.to) < 1e-6;
ALL_CHARTS.forEach(src => src.timeScale().subscribeVisibleLogicalRangeChange(r => {
  if (!r || (src !== chart && src !== activeChart)) return;
  ALL_CHARTS.forEach(c => {
    if (c === src) return;
    const pane = PANES.find(p => p.chart === c);
    if (pane && !panelOn(pane.id)) return;
    if (!sameRange(c.timeScale().getVisibleLogicalRange(), r)) c.timeScale().setVisibleLogicalRange(r);
  });
}));
function updateAxes() {          // only the bottom-most open panel shows the time axis
  const open = PANES.filter(p => panelOn(p.id));
  chart.timeScale().applyOptions({ visible: open.length === 0 });
  PANES.forEach(p => p.chart.timeScale().applyOptions({ visible: open.length > 0 && p === open[open.length - 1] }));
}
function syncRange(c) {             // snap a panel to the main chart's view
  const r = chart.timeScale().getVisibleLogicalRange();
  if (r) { c.timeScale().setVisibleLogicalRange(r); requestAnimationFrame(() => c.timeScale().setVisibleLogicalRange(r)); }
}
function quietly(fn) { fn(); }
function alignPanes() {             // self-correct: any open panel that drifted snaps back to the main chart
  const r = chart.timeScale().getVisibleLogicalRange();
  if (!r) return;
  PANES.forEach(p => {
    if (!panelOn(p.id) || p.chart === activeChart) return;
    if (!sameRange(p.chart.timeScale().getVisibleLogicalRange(), r)) p.chart.timeScale().setVisibleLogicalRange(r);
  });
}
setInterval(alignPanes, 500);

// ---------- per-candle values for the new panels (filled by their loaders) ----------
let liqMap = new Map(), fundRows = [], deltaMap = new Map(), cvdMap = new Map();
function fundAt(t) {                 // funding changes slowly: use the latest value at or before this candle
  let lo = 0, hi = fundRows.length - 1, ans = null;
  while (lo <= hi) { const m = (lo + hi) >> 1; if (fundRows[m][0] / 1000 + OFF <= t) { ans = fundRows[m][1]; lo = m + 1; } else hi = m - 1; }
  return ans;
}
function latestIn(map) {             // newest candle that actually has data in this map
  for (let i = bars.length - 1; i >= 0 && i >= bars.length - 50; i--) if (map.has(bars[i].time)) return bars[i].time;
  return bars.length ? bars[bars.length - 1].time : undefined;
}
function setSubLabels(t) {           // values for the hovered candle (or the newest one that has data)
  const hover = t !== undefined;
  if (!bars.length) return;
  const none = (have, what) => `<span class="dim">${have ? 'no data for this candle'
    : (tf === '1m' && coin !== 'BTC') ? '1-minute futures data is collected for BTC only (rate limit) - use 5m or higher' : 'waiting for ' + what}</span>`;
  const td = hover ? t : latestIn(deltaMap), tl = hover ? t : latestIn(liqMap);
  t = hover ? t : bars[bars.length - 1].time;
  const d = deltaMap.get(td), c = cvdMap.get(td);
  $('deltaval').innerHTML = d === undefined ? none(deltaMap.size, 'futures volume')
    : `<span class="${d >= 0 ? 'up' : 'down'}">${compactBtc(d)} ${coin}</span> <span class="dim">CVD</span> <span style="color:#22d3ee">${compactBtc(c)}</span>`;
  const f = fundAt(t);
  $('fundval').innerHTML = f === null ? none(fundRows.length, 'funding data')
    : `<span class="${f >= 0 ? 'up' : 'down'}">${fmtPct(f)}</span> <span class="dim">/8h · ${(f * 3 * 365).toFixed(1)}% a year · ${f >= 0 ? 'longs pay shorts' : 'shorts pay longs'}</span>`;
  const l = liqMap.get(tl);
  $('liqval').innerHTML = !l ? none(liqMap.size, 'liquidation data')
    : (l[0] || l[1]) ? `<span class="down">longs ${compactUsd(l[0])}</span> <span class="up">shorts ${compactUsd(l[1])}</span>`
    : '<span class="dim">no liquidations</span>';
}

// ---------- hover readout: date/time + OHLC of the candle under the cursor ----------
const fmtN = (n, d = 2) => Number(n).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
function showLegend(bar, volume) {
  if (!bar) { $('legend').innerHTML = ''; return; }
  const up = bar.close >= bar.open, c = up ? 'up' : 'down';
  const pd = Math.max(DEC, 2);
  $('legend').innerHTML = `<b>${fmtTime(bar.time)}</b>` +
    `<span class="k">O</span> <span class="${c}">${fmtN(bar.open, pd)}</span><span class="k">H</span> <span class="${c}">${fmtN(bar.high, pd)}</span>` +
    `<span class="k">L</span> <span class="${c}">${fmtN(bar.low, pd)}</span><span class="k">C</span> <span class="${c}">${fmtN(bar.close, pd)}</span>` +
    (() => {
      const v = volAt(bar.time);
      if (!v.total) return '';
      const brk = v.f ? ` <span class="dim">(spot ${fmtN(v.s, 1)} · futures ${fmtN(v.f, 1)})</span>` : '';
      return `<span class="k">Vol</span> ${fmtN(v.total, 1)} ${coin}${brk}`;
    })();
}
function legendForLast() {
  const vd = vol.data(); showLegend(bars[bars.length - 1], vd.length ? vd[vd.length - 1].value : undefined);
}
let hovering = false;
chart.subscribeCrosshairMove(p => {
  const bar = p.time !== undefined ? p.seriesData.get(candles) : null;
  hovering = !!bar;
  if (bar) { const v = p.seriesData.get(vol); showLegend(bar, v ? v.value : undefined); } else legendForLast();
  setSubLabels(bar ? p.time : undefined);
  mirrorCursor(p.time, null);
});
function mirrorCursor(time, except) {   // show the cursor's time line in every open panel
  PANES.forEach(pn => {
    if (pn === except) return;
    const pt = time !== undefined && panelOn(pn.id) ? pn.series.data().find(x => x.time === time) : null;
    if (pt) pn.chart.setCrosshairPosition(pt.value, time, pn.series); else pn.chart.clearCrosshairPosition();
  });
}
PANES.forEach(pn => pn.chart.subscribeCrosshairMove(p => {
  if (p.time === undefined) { if (!hovering) { legendForLast(); setSubLabels(); } chart.clearCrosshairPosition(); mirrorCursor(undefined, pn); return; }
  const bar = bars.find(b => b.time === p.time);
  if (bar) { chart.setCrosshairPosition(bar.close, p.time, candles); showLegend(bar); setSubLabels(p.time); }
  mirrorCursor(p.time, pn);
}));

let oiRows = [], oiOk = false, oiLast = 0;
function oiPoints() {                  // one point per candle so the panel lines up with the chart
  const byTime = new Map(oiRows.map(r => [r[0] / 1000 + OFF, r[1]]));
  return bars.map(b => byTime.has(b.time) ? { time: b.time, value: byTime.get(b.time) } : { time: b.time });
}
async function loadOI(force = true) {
  if (!panelOn('oi') || !bars.length) return;
  if (!force && oiOk && Date.now() - oiLast < 30000) return;   // live: refresh every 30s; setting up: every 5s
  oiLast = Date.now();
  const myTf = tf, myCoin = coin;
  const d = await getEarly('/api/oi?tf=' + tf + cq());
  if (myTf !== tf || myCoin !== coin) return;                   // timeframe or coin changed while loading
  const st = d.status;
  oiRows = d.rows; oiOk = st.state === 'ok' && oiRows.length > 0;
  const needsKey = st.state === 'no_key' || st.state === 'bad_key';
  $('oikey').placeholder = st.state === 'bad_key' ? 'paste the key again (or a new one)' : 'paste your Coinalyze API key';
  $('oisetup').classList.toggle('off', !needsKey);
  if (needsKey) $('oimsg').textContent = st.message;
  if (oiRows.length) {
    quietly(() => oiLine.setData(oiPoints())); syncRange(oiChart);
    $('oival').textContent = fmtB(st.last ?? oiRows[oiRows.length - 1][1]);
    if (st.change24h !== undefined) {
      $('oichg').textContent = `24h ${st.change24h >= 0 ? '+' : ''}${st.change24h.toFixed(2)}%`;
      $('oichg').className = st.change24h >= 0 ? 'up' : 'down';
    }
    const mk = st.coin_markets || [];
    $('oimk').textContent = mk.length ? '· ' + mk.join(', ') : '';
    $('oimk').className = 'dim';
  } else if (!needsKey) {
    oiLine.setData([]);
    $('oichg').textContent = ''; $('oimk').textContent = '';
    $('oival').textContent = st.state !== 'ok' ? (st.message || 'connecting...')
      : (tf === '1m' && coin !== 'BTC') ? '1-minute futures data is BTC-only - use 5m or higher'
      : (st.coin_markets && !st.coin_markets.length && st.coin_ready === false && st.markets && st.markets.length) ? `loading ${coin} futures...`
      : `loading ${coin}...`;
  }
}
$('oisave').onclick = async () => {
  const key = $('oikey').value.trim();
  if (!key) return;
  await fetch('/api/coinalyze-key', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key }) });
  $('oikey').value = ''; $('oisetup').classList.add('off'); $('oival').textContent = 'checking key...';
  [2000, 5000, 10000, 20000].forEach(ms => setTimeout(() => tick(loadOI), ms));
};

function calcRSI(closes, n = 14) {
  const out = new Array(closes.length).fill(null);
  if (closes.length <= n) return out;
  let g = 0, l = 0;
  for (let i = 1; i <= n; i++) { const d = closes[i] - closes[i - 1]; if (d > 0) g += d; else l -= d; }
  g /= n; l /= n; out[n] = l === 0 ? 100 : 100 - 100 / (1 + g / l);
  for (let i = n + 1; i < closes.length; i++) {
    const d = closes[i] - closes[i - 1];
    g = (g * (n - 1) + Math.max(d, 0)) / n; l = (l * (n - 1) + Math.max(-d, 0)) / n;
    out[i] = l === 0 ? 100 : 100 - 100 / (1 + g / l);
  }
  return out;
}
let bars = [], rsiLast = 0;
function rsiPoints() {
  const r = calcRSI(bars.map(b => b.close));
  return bars.map((b, i) => r[i] === null ? { time: b.time } : { time: b.time, value: r[i] });
}
function showRSIValue(pts) {
  const last = pts[pts.length - 1];
  if (last && last.value !== undefined) {
    $('rsival').textContent = last.value.toFixed(1);
    $('rsival').style.color = last.value >= 70 ? DOWN : last.value <= 30 ? UP : '#e2e8f0';
  }
}

const toBar = r => ({ time: r[0] / 1000 + OFF, open: r[1], high: r[2], low: r[3], close: r[4] });
// Volume bars = Coinbase spot volume + futures volume from Binance/Bybit/OKX/... (Coinalyze), both in coins.
let spotV = new Map(), futV = new Map(), futVKey = '';
function volAt(t) {
  const s = spotV.get(t) || 0, f = panelOn('futvol') && futV.has(t) ? futV.get(t)[0] : 0;
  return { s, f, total: s + f, hasFut: futV.has(t) };
}
const volColor = (o, c) => c >= o ? 'rgba(38,208,165,.35)' : 'rgba(255,91,107,.35)';
const toVol = r => { const t = r[0] / 1000 + OFF; spotV.set(t, r[5]); return { time: t, value: volAt(t).total, color: volColor(r[1], r[4]) }; };
function rebuildVol() { if (bars.length) vol.setData(bars.map(b => ({ time: b.time, value: volAt(b.time).total, color: volColor(b.open, b.close) }))); }
async function loadFutVol() {
  if (!bars.length) return;
  const myTf = tf, myCoin = coin;
  const rows = await getEarly('/api/futvol?tf=' + tf + cq());
  if (myTf !== tf || myCoin !== coin) return;
  const old = futV, key = myCoin + '|' + myTf;
  futV = new Map(rows.map(r => [r[0] / 1000 + OFF, [r[1], r[2]]]));
  if (old.size && futVKey === key) {   // the newest candles' futures volume only grows while they form: if a market's
    for (const b of bars.slice(-2)) {  // latest bar is missing from one refresh, keep the bigger number (no flicker)
      const o = old.get(b.time), n = futV.get(b.time);
      if (o && (!n || n[0] < o[0])) futV.set(b.time, o);
    }
  }
  futVKey = key;
  rebuildVol();
  buildDelta();
  if (!hovering) { legendForLast(); setSubLabels(); }
}
function buildDelta() {              // buyers minus sellers = buy volume - (volume - buy volume)
  deltaMap = new Map(); cvdMap = new Map();
  let cum = 0, started = false;
  const hist = [], line = [];
  for (const b of bars) {
    const f = futV.get(b.time);
    if (!f) { hist.push({ time: b.time }); line.push(started ? { time: b.time, value: cum } : { time: b.time }); continue; }
    const d = 2 * f[1] - f[0];
    cum += d; started = true;
    deltaMap.set(b.time, d); cvdMap.set(b.time, cum);
    hist.push({ time: b.time, value: d, color: d >= 0 ? 'rgba(38,208,165,.7)' : 'rgba(255,91,107,.7)' });
    line.push({ time: b.time, value: cum });
  }
  deltaHist.setData(hist); cvdLine.setData(line); syncRange(deltaChart);
}
async function loadLiq() {
  if (!panelOn('liq') || !bars.length) return;
  const myTf = tf, myCoin = coin;
  const rows = await getEarly('/api/liq?tf=' + tf + cq());
  if (myTf !== tf || myCoin !== coin) return;
  liqMap = new Map(rows.map(r => [r[0] / 1000 + OFF, [r[1], r[2]]]));
  liqShort.setData(bars.map(b => liqMap.has(b.time) ? { time: b.time, value: liqMap.get(b.time)[1] } : { time: b.time }));
  liqLong.setData(bars.map(b => liqMap.has(b.time) ? { time: b.time, value: -liqMap.get(b.time)[0] } : { time: b.time }));
  syncRange(liqChart);
  if (!hovering) setSubLabels();
}
async function loadFunding() {
  if (!panelOn('funding') || !bars.length) return;
  const myTf = tf, myCoin = coin;
  const rows = await getEarly('/api/funding?tf=' + tf + cq());
  if (myTf !== tf || myCoin !== coin) return;
  fundRows = rows;
  fundHist.setData(bars.map(b => {
    const f = fundAt(b.time);
    return f === null ? { time: b.time } : { time: b.time, value: f, color: f >= 0 ? 'rgba(38,208,165,.65)' : 'rgba(255,91,107,.65)' };
  }));
  syncRange(fundChart);
  if (!hovering) setSubLabels();
}
const loadFutures = () => { tick(loadOI); tick(loadFutVol); tick(loadLiq); tick(loadFunding); };
// Futures panels: ask for their data at the same moment as the candles (it used to wait for the candles to finish).
// The loaders above then pick up the answer that's already on its way instead of asking again.
const early = new Map();                 // url -> { p: the request, at: when it was sent }
function askEarly(url) { const p = getJSON(url); p.catch(() => {}); early.set(url, { p, at: Date.now() }); }
function getEarly(url) {
  const h = early.get(url); early.delete(url);
  return h && Date.now() - h.at < 5000 ? h.p : getJSON(url);
}
function prefetchFutures() {
  const q = '?tf=' + tf + cq();
  if (panelOn('oi')) askEarly('/api/oi' + q);
  askEarly('/api/futvol' + q);
  if (panelOn('liq')) askEarly('/api/liq' + q);
  if (panelOn('funding')) askEarly('/api/funding' + q);
}

// Re-fit every price axis to the data on screen. Dragging or zooming a price axis turns automatic fitting off
// (and it would stay off - e.g. still showing SOL's $140 range on the BTC chart), so coin and timeframe
// changes turn it back on.
function refitPrices() {
  chart.priceScale('right').applyOptions({ autoScale: true });
  [rsiChart, deltaChart, oiChart, fundChart, liqChart].forEach(c => c.priceScale('right').applyOptions({ autoScale: true }));
  deltaChart.priceScale('cvd').applyOptions({ autoScale: true });
}
function showRecent() {            // start zoomed in on the last ~150 candles (scroll/zoom freely after)
  const n = candles.data().length;
  chart.timeScale().setVisibleLogicalRange({ from: n - 150, to: n + 5 });
  [50, 250].forEach(ms => setTimeout(alignPanes, ms));
}

let candleReq = 0, candleBusy = false, chartMsg = '', lastLoading = null, lastCounts = {};
// the yellow note over the chart: data still downloading, or not enough candles to draw this coin/timeframe yet
function showCoinNote() {
  let msg = lastLoading ? lastLoading + ' - everything fills in as soon as it arrives' : '';
  if (!msg && chartMsg) {
    const n = lastCounts[tf] || 0, other = Object.keys(lastCounts).filter(t => t !== tf && (lastCounts[t] || 0) >= 2);
    msg = `${coin} can't be viewed on ${tf} yet - only ${n} candle${n === 1 ? '' : 's'} so far` +
          (other.length ? ` (try ${other.slice(0, 3).join(' / ')})` : ' - still collecting data');
  }
  $('coinnote').classList.toggle('off', !msg);
  if (msg) $('coinnote').textContent = msg;
}
// ---------- charts you've already looked at stay in memory ----------
// Switching back to a coin/timeframe you've seen shows it instantly from memory, then fetches only the candles
// that arrived since (instead of downloading 3,000 again). Kept up to 30 minutes; after that it reloads in full.
const chartCache = new Map();            // 'BTC|15m' -> { rows: raw candle rows, at: when last brought up to date }
const CACHE_MS = 30 * 60 * 1000, KEEP = 3000;
function mergeRows(old, add) {           // replace anything at/after the first new candle, keep the newest 3000
  if (!add.length) return old;
  const t0 = add[0][0];
  return old.filter(r => r[0] < t0).concat(add).slice(-KEEP);
}
function forgetCoin(c) { for (const k of [...chartCache.keys()]) if (k.startsWith(c + '|')) chartCache.delete(k); }
function drawAll(rows) {                 // put a whole history on the chart
  bars = rows.map(toBar);
  spotV = new Map(); candles.setData(bars); vol.setData(rows.map(toVol));
  const pts = rsiPoints(); quietly(() => rsiLine.setData(pts)); syncRange(rsiChart); showRSIValue(pts); rsiLast = pts[pts.length - 1].time;
  drawSessions(lastSessions); legendForLast(); drawBotOnChart(); drawBotShapes(); drawVwap(true);
}
function drawNewest(rows) {              // add/refresh only the newest candle(s)
  rows.forEach(r => {
    const b = toBar(r);
    if (!bars.length || b.time < bars[bars.length - 1].time) return;
    if (b.time === bars[bars.length - 1].time) bars[bars.length - 1] = b; else bars.push(b);
    candles.update(b); vol.update(toVol(r));
  });
  const pts = rsiPoints();
  const from = Math.max(0, pts.findIndex(p => p.time >= rsiLast));   // only the newest point(s) can change
  pts.slice(from).forEach(p => rsiLine.update(p));
  rsiLast = pts[pts.length - 1].time;
  showRSIValue(pts);
  if (!hovering) legendForLast();
}
async function catchUp(key, myTf, myCoin, myReq) {   // after showing a remembered chart: fetch what's new since
  const c = chartCache.get(key);
  if (!c) return;
  const rows = await getJSON(`/api/candles?tf=${myTf}&since=${c.rows[c.rows.length - 1][0]}&tail=${KEEP}&coin=${myCoin}`);
  if (myTf !== tf || myCoin !== coin || myReq !== candleReq) return;
  if (rows.length >= KEEP) { chartCache.set(key, { rows, at: Date.now() }); drawAll(rows); return; }   // away too long
  chartCache.set(key, { rows: mergeRows(c.rows, rows), at: Date.now() });
  drawNewest(rows);
}
async function loadCandles(full) {
  const myTf = tf, myCoin = coin, myReq = full ? ++candleReq : candleReq, key = myCoin + '|' + myTf;
  if (!full && !bars.length) {          // the chart is empty (opened while history was downloading): load it whole
    if (candleBusy) return;
    candleBusy = true;
    try { await loadCandles(true); if (bars.length) { refitPrices(); showRecent(); loadFutures(); } } finally { candleBusy = false; }
    return;
  }
  if (full) {
    const c = chartCache.get(key);
    if (c && Date.now() - c.at < CACHE_MS && c.rows.length >= 2) {   // seen before: draw it now, top up after
      chartMsg = ''; showCoinNote();
      drawAll(c.rows);
      tick(() => catchUp(key, myTf, myCoin, myReq));
      return;
    }
  }
  const rows = await getJSON(`/api/candles?tf=${tf}&tail=${full ? KEEP : 3}${cq()}`);
  if (myTf !== tf || myCoin !== coin || myReq !== candleReq) return;   // a newer timeframe/coin/load won
  if (full) { chartMsg = rows.length >= 2 ? '' : 'empty'; showCoinNote(); }
  if (!rows.length) {
    if (full) { bars = []; candles.setData([]); vol.setData([]); rsiLine.setData([]); chartCache.delete(key); }
    return;
  }
  if (full) {
    if (rows.length >= 2 && !lastLoading) chartCache.set(key, { rows, at: Date.now() });
    drawAll(rows);
  } else {
    const c = chartCache.get(key);
    if (c) { c.rows = mergeRows(c.rows, rows); c.at = Date.now(); }
    drawNewest(rows);
  }
}

document.querySelectorAll('#tfbar button[data-tf]').forEach(b => {
  b.classList.toggle('on', b.dataset.tf === tf);
  b.onclick = () => {
    tf = b.dataset.tf; localStorage.setItem('tf', tf);
    document.querySelectorAll('#tfbar button[data-tf]').forEach(x => x.classList.toggle('on', x === b));
    refitPrices(); prefetchFutures();
    loadCandles(true).then(() => { refitPrices(); showRecent(); }).then(loadFutures);
  };
});

// ---------- walls on chart + side panel ----------
let wallLines = [], BUCKET = coin === 'BTC' ? 25 : 1;
// ---------- dropdown menus ----------
function loadPref(k, dflt) { try { const v = JSON.parse(localStorage.getItem(k)); return v ?? dflt; } catch (e) { return dflt; } }
function savePref(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }
// close menus on outside clicks (composedPath still knows where the click was even if the menu redrew itself)
document.addEventListener('click', e => { const path = e.composedPath(); document.querySelectorAll('.dd.open').forEach(d => { if (!path.includes(d)) d.classList.remove('open'); }); });
['linesdd', 'exdd', 'panelsdd', 'coindd', 'healthdd'].forEach(id => $(id).querySelector('button, #status').onclick = e => {
  e.stopPropagation(); $(id).classList.toggle('open'); if (id === 'healthdd') tick(loadHealth); });

// ---------- order lines: pick which size ranges get a line on the chart ----------
// Five size ranges per coin. BTC: 15/25/35/45/65 BTC (your picks). Other coins: sizes measured from their own
// order book (only the biggest ~5% / 2.5% / 1% / 0.5% / 0.2% of price levels reach them).
const TIER_STYLE = [
  { w: 1, bid: '#2e7d5b', ask: '#8e3b3b' }, { w: 2, bid: '#26a69a', ask: '#c94b4b' }, { w: 2, bid: '#3ddc97', ask: '#ff5c5c' },
  { w: 3, bid: '#7cf5c0', ask: '#ff8a80' }, { w: 4, bid: '#c8ffe6', ask: '#ffc2bd' },
];
let TIERS = [];
const fmtSize = v => v >= 1000 ? (v / 1000).toFixed(v >= 10000 ? 0 : 1) + 'K' : v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v.toFixed(2);
function setTiers(mins) {
  const key = JSON.stringify(mins || []);
  if (key === JSON.stringify(TIERS.map(t => t.min))) return;
  TIERS = (mins || []).map((m, k, arr) => ({ min: m, max: k + 1 < arr.length ? arr[k + 1] : Infinity, ...TIER_STYLE[k],
    label: k + 1 < arr.length ? `${fmtSize(m)}+  (${fmtSize(m)}–${fmtSize(arr[k + 1])})` : `${fmtSize(m)}+` }));
  renderLinesMenu(); drawBigLines(lastBig);
}
let lineTiers = new Set(loadPref('lineTierIdx', [0, 1, 2, 3, 4])), lastBig = [];      // chosen ranges (by position)
function renderLinesMenu() {
  if (!TIERS.length) {
    $('linesmenu').innerHTML = `<div class="dim" style="padding:6px 8px">measuring ${coin}'s order book - size ranges appear in a minute</div>`;
    $('linesbtn').textContent = `${coin} lines ▾`; return;
  }
  $('linesmenu').innerHTML = TIERS.map((t, k) => `<label><input type="checkbox" data-t="${k}" ${lineTiers.has(k) ? 'checked' : ''}>
      <span class="sw" style="border-top-width:${t.w + 1}px;border-color:${t.bid}"></span><span class="sw" style="border-top-width:${t.w + 1}px;border-color:${t.ask};margin-left:-4px"></span>${t.label} ${coin}</label>`).join('') +
    `<div class="row"><button data-all="1">all</button><button data-all="0">none</button></div>`;
  $('linesmenu').querySelectorAll('input').forEach(cb => cb.onchange = () => {
    cb.checked ? lineTiers.add(+cb.dataset.t) : lineTiers.delete(+cb.dataset.t); linesChanged();
  });
  $('linesmenu').querySelectorAll('[data-all]').forEach(b => b.onclick = () => {
    lineTiers = new Set(b.dataset.all === '1' ? TIERS.map((t, k) => k) : []); renderLinesMenu(); linesChanged();
  });
  const picked = TIERS.filter((t, k) => lineTiers.has(k)).map(t => fmtSize(t.min) + '+');
  $('linesbtn').textContent = (picked.length === TIERS.length ? `all ${fmtSize(TIERS[0].min)}+` : picked.length ? picked.join(' ') : 'off') + ` ${coin} ▾`;
}
function linesChanged() { savePref('lineTierIdx', [...lineTiers]); renderLinesMenu(); drawBigLines(lastBig); }
const tierIdx = size => TIERS.findIndex(t => size >= t.min && size < t.max);

function drawBigLines(big) {          // solid lines on the chart for the chosen size ranges
  lastBig = big;
  wallLines.forEach(l => candles.removePriceLine(l));
  wallLines = big.filter(w => { const k = tierIdx(w.size); return k >= 0 && lineTiers.has(k); }).slice(0, 20).map(w => {
    const t = TIERS[tierIdx(w.size)];
    return candles.createPriceLine({
      price: w.price + BUCKET / 2, color: w.side === 'bid' ? t.bid : t.ask, lineWidth: t.w, lineStyle: 0,
      axisLabelVisible: true, title: `${w.side === 'bid' ? 'BID' : 'ASK'} ${fmtSize(w.size)}`,
    });
  });
}

// ---------- which exchanges' order books to look at ----------
let exList = [], exPicked = loadPref('exPicked', null);   // null = all
const exParam = () => (exPicked && exPicked.length) ? '&ex=' + exPicked.join(',') : '';
function renderExMenu() {
  const on = id => !exPicked || exPicked.includes(id);
  $('exmenu').innerHTML = exList.map(e => `<label><input type="checkbox" data-ex="${e.id}" ${on(e.id) ? 'checked' : ''}>
      <span style="color:${e.live ? UP : '#4b5566'}">●</span> ${e.name}${e.live ? '' : ' <span class="dim">(not responding)</span>'}</label>`).join('') +
    `<div class="row"><button data-all="1">all</button></div>`;
  $('exmenu').querySelectorAll('input').forEach(cb => cb.onchange = () => {
    let cur = exPicked ? [...exPicked] : exList.map(e => e.id);
    cur = cb.checked ? [...new Set([...cur, cb.dataset.ex])] : cur.filter(x => x !== cb.dataset.ex);
    if (!cur.length) { cb.checked = true; return; }                 // keep at least one
    exPicked = cur.length === exList.length ? null : cur; exChanged();
  });
  $('exmenu').querySelector('[data-all]').onclick = () => { exPicked = null; exChanged(); };
  const names = exPicked ? exList.filter(e => exPicked.includes(e.id)).map(e => e.name) : [];
  $('exbtn').textContent = (!exPicked ? `All ${exList.length} exchanges` : names.join(' + ')) + ' ▾';
}
function exChanged() {
  savePref('exPicked', exPicked); renderExMenu();
  tick(loadSummary); tick(loadHeat); if (wallRange !== 'now') tick(loadLevels);
}

const SESSION_COLORS = { 'Asia': '#f2c94c', 'London': '#56ccf2', 'New York': '#c084fc' };
const SESSION_SHORT = { 'Asia': 'ASIA', 'London': 'LDN', 'New York': 'NY' };
// Session highs/lows as rays: start at the candle whose wick made the high/low and run right to the newest candle.
let sessionRays = [], lastSessions = [], sessionKey = '';
function barAt(tSec) {                 // the candle on the current timeframe that contains this moment
  let lo = 0, hi = bars.length - 1, ans = -1;
  while (lo <= hi) { const m = (lo + hi) >> 1; if (bars[m].time <= tSec) { ans = m; lo = m + 1; } else hi = m - 1; }
  return ans;
}
function drawSessions(levels) {
  lastSessions = levels;
  const key = JSON.stringify(levels) + tf + bars.length;
  if (key === sessionKey) return;                 // nothing changed -> don't redraw
  sessionKey = key;
  sessionRays.forEach(sr => chart.removeSeries(sr));
  sessionRays = [];
  if (!bars.length || tf === '1d' || tf === '1w' || !panelOn('sessions')) return;   // (a session fits inside one daily candle)
  const endIdx = bars.length - 1;
  for (const s of levels) {
    for (const [kind, price, t] of [['H', s.high, s.high_t], ['L', s.low, s.low_t]]) {
      const startIdx = barAt(t / 1000 + OFF);
      if (startIdx < 0) continue;
      const pts = startIdx === endIdx
        ? [{ time: bars[startIdx].time, value: price }]
        : [{ time: bars[startIdx].time, value: price }, { time: bars[endIdx].time, value: price }];
      const ray = chart.addLineSeries({
        color: SESSION_COLORS[s.name], lineWidth: 2, lineStyle: 2, priceLineVisible: false,
        lastValueVisible: true, crosshairMarkerVisible: false, pointMarkersVisible: startIdx === endIdx,
        title: `${SESSION_SHORT[s.name]} ${kind}${s.active ? ' (live)' : ''}`,
        autoscaleInfoProvider: () => null,
      });
      ray.setData(pts);
      sessionRays.push(ray);
    }
  }
}

let wallRange = localStorage.getItem('wallRange') || 'now', lastMid = null, lastNowWalls = [];
document.querySelectorAll('#wallbar button[data-w]').forEach(b => {
  b.classList.toggle('on', b.dataset.w === wallRange);
  b.onclick = () => {
    wallRange = b.dataset.w; localStorage.setItem('wallRange', wallRange);
    document.querySelectorAll('#wallbar button[data-w]').forEach(x => x.classList.toggle('on', x === b));
    if (wallRange === 'now') drawWalls(lastNowWalls); else { $('walls').innerHTML = '<div class="dim" style="padding:3px 10px">loading...</div>'; tick(loadLevels); }
  };
});

const RANGE_TXT = { '1h': 'hour', '4h': '4 hours', '1d': 'day', '1w': 'week' };
async function loadLevels() {
  if (wallRange === 'now') return;
  const myKey = wallRange + exParam() + coin;
  const r = await getJSON('/api/levels?range=' + wallRange + exParam() + cq());
  if (myKey !== wallRange + exParam() + coin || wallRange === 'now') return;
  if (!r || !r.levels.length) { $('walls').innerHTML = '<div class="dim" style="padding:3px 10px">not enough recording yet</div>'; $('wallnote').textContent = ''; return; }
  const hrs = r.covered / 3600000;
  $('wallnote').textContent = r.covered < r.span * 0.9
    ? `avg ${coin} resting · only ${hrs < 1 ? Math.round(hrs * 60) + ' min' : hrs.toFixed(1) + ' h'} recorded so far`
    : `avg ${coin} resting over the last ${RANGE_TXT[wallRange]} ($${r.step} levels)`;
  const mid = lastMid || r.levels[0].price;
  $('walls').innerHTML = r.levels.slice().sort((a, b) => b.price - a.price).map(w => {
    const d = (w.price - mid) / mid * 100;
    return `<div class="wall ${w.side}"><span class="side ${w.side === 'bid' ? 'up' : 'down'}">${w.side.toUpperCase()}</span>
      <span>${px(w.price)}</span><span class="r">${fmtSize(w.size)} avg</span>
      <span class="r dim">${d >= 0 ? '+' : ''}${d.toFixed(2)}%</span></div>`;
  }).join('');
}

function drawWalls(walls) {
  lastNowWalls = walls;
  if (wallRange !== 'now') return;
  $('wallnote').textContent = 'resting right now · big vs. nearby levels';
  $('walls').innerHTML = walls.length ? walls.slice().sort((a, b) => b.price - a.price).map(w => `
    <div class="wall ${w.side}"><span class="side ${w.side === 'bid' ? 'up' : 'down'}">${w.side.toUpperCase()}</span>
    <span>${px(w.price)}</span><span class="r">${fmtSize(w.size)} ${coin}</span>
    <span class="r dim">${w.dist_pct >= 0 ? '+' : ''}${w.dist_pct.toFixed(2)}%</span></div>`).join('')
    : '<div class="dim" style="padding:3px 10px">no walls right now</div>';
}

function drawLadder(ladder, walls, mid) {
  const max = Math.max(...ladder.map(r => r[2]), 1e-9);
  const isWall = new Set(walls.map(w => w.side + w.price));
  let html = '', midDone = false;
  for (const [side, price, size, parts] of ladder) {
    if (!midDone && side === 'bid') { html += `<div class="lvl mid"><span>${money(mid, Math.max(DEC, 2))}</span><span class="dim" style="font-size:10px;font-weight:500;padding-left:8px">mid price</span><span></span></div>`; midDone = true; }
    const tip = parts ? Object.entries(parts).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k}: ${fmtSize(v)}`).join('  ·  ') : '';
    html += `<div class="lvl ${side} ${isWall.has(side + price) ? 'wall' : ''}" title="${tip}"><span>${px(price)}</span>
      <div class="bar" style="width:${Math.max(2, size / max * 100)}%"></div><span class="r">${size >= 100 ? fmtSize(size) : size.toFixed(2)}</span></div>`;
  }
  const el = $('ladder'), keep = el.scrollTop;
  el.innerHTML = html; el.scrollTop = keep;
}

let firstLadder = true;
async function loadSummary() {
  const myEx = exParam(), myCoin = coin;
  const s = await getJSON('/api/summary?x=1' + exParam() + cq());
  if (myEx !== exParam() || myCoin !== coin) return;
  BUCKET = s.bucket || BUCKET;
  if (s.decimals !== undefined && s.decimals !== DEC) { DEC = s.decimals; applyPrecision(); }
  setTiers(s.tiers);
  lastLoading = s.loading || null; lastCounts = s.counts || {}; showCoinNote();
  if (lastLoading) forgetCoin(myCoin);            // history still downloading: don't remember half-filled charts
  if (s.exchanges) {
    const changed = JSON.stringify(s.exchanges) !== JSON.stringify(exList);
    exList = s.exchanges;
    if (exPicked) exPicked = exPicked.filter(id => exList.some(e => e.id === id));
    if (exPicked && !exPicked.length) exPicked = null;
    if (changed && !$('exdd').classList.contains('open')) renderExMenu();
    const shown = exList.filter(e => !exPicked || exPicked.includes(e.id));
    $('bookex').innerHTML = shown.map(e => `<span style="color:${e.live ? UP : '#4b5566'}" title="${e.live ? 'live' : 'not responding'}">● ${e.name}</span>`).join('');
  }
  drawSessions(s.session_levels || []);
  $('sess').textContent = s.sessions.join(' + ') + (s.sessions[0] === 'Off-hours' ? '' : ' session');
  if (s.mid) {
    if (lastMid !== null && s.mid !== lastMid) {
      const el = $('price'); el.classList.remove('tickup', 'tickdown'); void el.offsetWidth;
      el.classList.add(s.mid > lastMid ? 'tickup' : 'tickdown'); clearTimeout(el._t); el._t = setTimeout(() => el.classList.remove('tickup', 'tickdown'), 900);
    }
    $('price').textContent = money(s.mid, Math.max(DEC, 2));
    document.title = `${coin} ${money(s.mid, Math.max(DEC, 2))} · Crypto Terminal`;
    lastMid = s.mid;
    drawWalls(s.walls); drawLadder(s.ladder, s.walls, s.mid); drawBigLines(s.big || []);
    if (firstLadder) {                 // centre the mid price inside the ladder only (never scroll the page itself)
      const m = document.querySelector('.lvl.mid'), el = $('ladder');
      if (m) el.scrollTop = Math.max(0, m.offsetTop - el.offsetTop - el.clientHeight / 2);
      firstLadder = false;
    }
    const age = (s.server_time - s.book_ts) / 1000;
    $('status').classList.toggle('live', age < 20);
    const dc = s.datacheck, nprob = dc ? dc.warn + dc.bad : 0;
    $('stxt').textContent = (age < 20 ? 'live' : `stale (${Math.round(age)}s)`) + (nprob ? ` · ${nprob} data ${nprob === 1 ? 'issue' : 'issues'}` : '');
    $('status').classList.toggle('dcbad', !!(dc && dc.bad)); $('status').classList.toggle('dcwarn', !!(dc && !dc.bad && dc.warn));
  } else {                       // none of the selected exchanges is responding right now
    drawWalls([]); drawBigLines([]);
    $('ladder').innerHTML = '<div class="dim" style="padding:8px 12px">no order book from the selected exchange(s) right now</div>';
    $('status').classList.remove('live'); $('stxt').textContent = 'no order book';
  }
  if (s.change24h !== undefined) {
    $('chg').textContent = `24h ${s.change24h >= 0 ? '+' : ''}${s.change24h.toFixed(2)}%`;
    $('chg').className = 'chip num ' + (s.change24h >= 0 ? 'up' : 'down');
  }
}

// ---------- liquidity heatmap ----------
let hr = localStorage.getItem('heatRange') || '2h', heatZoomed = false;
const INFERNO = [[0, '#000004'], [0.2, '#320a5e'], [0.4, '#781c6d'], [0.6, '#bc3754'], [0.8, '#f98e09'], [1, '#fcffa4']];
document.querySelectorAll('#heatbar button[data-r]').forEach(b => {
  b.classList.toggle('on', b.dataset.r === hr);
  b.onclick = () => {
    hr = b.dataset.r; localStorage.setItem('heatRange', hr); heatZoomed = false;
    document.querySelectorAll('#heatbar button[data-r]').forEach(x => x.classList.toggle('on', x === b));
    $('heatnote').textContent = 'loading...';
    Plotly.purge('heatplot'); tick(loadHeat);
  };
});

// CoinGlass-style: dark base, liquidity from teal -> green -> yellow, small orders fade out.
const HEATSCALE = [[0, '#140f2e'], [0.15, '#2d2470'], [0.4, '#1f6f8f'], [0.65, '#2fb67c'], [0.85, '#a8e04a'], [1, '#f5f35a']];

async function loadHeat() {
  const myKey = hr + exParam() + coin;
  const h = await getJSON('/api/heatmap?range=' + hr + exParam() + cq());
  if (myKey !== hr + exParam() + coin) return;
  if (!h) { $('heatnote').textContent = `no ${coin} order book data yet`; Plotly.purge('heatplot'); return; }
  const sinceTxt = new Date(h.since).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  $('heatnote').textContent = (Date.now() - h.since < h.span)
    ? `showing everything recorded so far (since ${sinceTxt}) · fills in as you keep recording`
    : 'brighter = bigger resting orders';
  if (h.exchanges && h.exchanges.length > 1) {
    $('heatnote').textContent += ` · ${h.exchanges.length} exchanges`;
    $('heatnote').title = h.exchanges.join(' + ');
  }

  // Compare every price level to the typical (median) one: normal liquidity stays dark,
  // 1.2x typical starts to glow, 5x typical or more is full yellow.
  const vals = h.z.flat().filter(v => v > 0).sort((a, b) => a - b);
  const typical = vals.length ? vals[Math.floor(vals.length / 2)] : 1;
  const z = h.z.map(r => r.map(v => {
    if (v === null) return null;
    const n = Math.min(Math.max((v / typical - 1.2) / 3.8, 0), 1);
    return n <= 0 ? 0 : n;
  }));
  const t = h.t.map(x => new Date(x));
  const c = h.candles || [];
  const when = hr === '2h' ? '%I:%M %p' : '%b %d %I:%M %p';

  const traces = [
    { type: 'heatmap', x: t, y: h.price, z, customdata: h.z, colorscale: HEATSCALE, zmin: 0, zmax: 1,
      showscale: false, xgap: 0, ygap: 0,
      hovertemplate: `%{x|${when}}<br>$%{y:,.${DEC}f}<br>%{customdata:.2f} ${coin} resting<extra></extra>`, hoverongaps: false },
    { type: 'candlestick', x: c.map(r => new Date(r[0])), open: c.map(r => r[1]), high: c.map(r => r[2]),
      low: c.map(r => r[3]), close: c.map(r => r[4]), whiskerwidth: 0,
      increasing: { line: { color: UP, width: 1 }, fillcolor: UP },
      decreasing: { line: { color: DOWN, width: 1 }, fillcolor: DOWN }, hoverinfo: 'skip' },
  ];
  // frame the view around price action with room above/below to see nearby walls
  let yr, xr;
  if (c.length) {
    const lo = Math.min(...c.map(r => r[3])), hi = Math.max(...c.map(r => r[2])), pad = Math.max((hi - lo) * 0.35, hi * 0.004);
    yr = [lo - pad, hi + pad];
  }
  const gd = $('heatplot');
  if (heatZoomed && gd.layout && gd.layout.xaxis) {          // keep the user's zoom/pan between refreshes
    xr = gd.layout.xaxis.range.slice(); yr = gd.layout.yaxis.range.slice();
  }
  Plotly.react('heatplot', traces, {
    paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: '#140f2e',
    font: { color: '#8b97ab', family: "'JetBrains Mono', ui-monospace, Consolas, monospace", size: 10.5 },
    margin: { l: 10, r: 64, t: 6, b: 26 }, showlegend: false, uirevision: hr + coin, dragmode: 'pan',
    xaxis: { gridcolor: 'rgba(148,163,184,0.05)', rangeslider: { visible: false }, range: xr, linecolor: 'rgba(148,163,184,.12)' },
    yaxis: { gridcolor: 'rgba(148,163,184,0.05)', tickprefix: '$', range: yr, side: 'right', linecolor: 'rgba(148,163,184,.12)' },
  }, { displayModeBar: false, responsive: true, scrollZoom: true, doubleClick: false });
  if (!gd._zoomHooked) {
    gd._zoomHooked = true;
    gd.on('plotly_relayout', e => { if (Object.keys(e).some(k => k.includes('range'))) heatZoomed = true; });
    gd.addEventListener('dblclick', () => { heatZoomed = false; tick(loadHeat); });   // reset to auto framing
  }
}

// ---------- paper bots: tabbed panel, trade markers and position lines on the chart ----------
const BOT_PANEL = { b3: 'trades3', b4: 'trades4', b5: 'trades5', b6: 'trades6', b7: 'trades7', b8: 'trades8', b9: 'trades9', b2: 'trades2' };
const BOT_TAG = { b2: 'VWAP', b3: 'PRJ', b4: 'SMART', b5: 'BE', b6: 'TREND', b7: 'FLOOR', b8: 'LEARN', b9: 'AMD' };
const BOT_STRAT = { b2: 'VWAP reversion', b3: 'Reversal + continuation (control)', b4: 'Project + Smart Exits', b5: 'Project + Breakeven',
                    b6: 'Project + Trendlines', b7: 'Project + Floors/Ceilings', b8: 'Project + Learned Filter', b9: 'Project + AMD' };
const BOT_DRAW = new Set(['b6', 'b7', 'b9']);           // bots that draw lines/levels on the chart (Trendlines, Floors/Ceilings, AMD)
let botsData = null, botLines = [], botTab = localStorage.getItem('botTab');
if (!BOT_PANEL[botTab]) botTab = 'b3';                    // Bot 1 was retired - fall back to Project
const SHORT = { SWEEP: 'SWP', REVERSAL: 'REV', CONTINUATION: 'CONT' };
const shortSetup = s => SHORT[s] || s;
const fmtUsd = (v, sign = true) => (sign && v >= 0 ? '+' : v < 0 ? '-' : '') + '$' + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const timeShort = ms => { const d = new Date(ms); return `${MONTHS[d.getMonth()]} ${d.getDate()} ${clock(d)}`; };
const reasonTxt = r => Object.entries(r || {}).map(([k, v]) => `${k}: ${v}`).join(' · ');
document.querySelectorAll('#bottabs button[data-b]').forEach(b => {
  b.classList.toggle('on', b.dataset.b === botTab);
  b.onclick = () => { botTab = b.dataset.b; localStorage.setItem('botTab', botTab);
    document.querySelectorAll('#bottabs button[data-b]').forEach(x => x.classList.toggle('on', x === b)); renderBot(); drawBotOnChart(); drawBotShapes(); tick(loadBot); };
});
async function loadBot() {
  const myCoin = coin, myTab = botTab;               // only this coin + the open tab's checklist (keeps it small)
  const d = await getJSON(`/api/bots?bot=${myTab}${cq()}`);
  if (!d || !d.b3 || myCoin !== coin) return;          // the coin changed while this was loading - a newer load follows
  botsData = d;
  for (const k of Object.keys(BOT_PANEL)) {
    const x = d[k]; if (!x) continue;
    const op = x.open.reduce((a, p) => a + (p.unrealized || 0), 0);       // open trades at the live price count too
    const pct = ((x.equity + op) / x.start - 1) * 100;
    $('bt_' + k).textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%`;
    $('bt_' + k).title = `closed ${fmtUsd(x.equity - x.start)} · open ${x.open.length ? fmtUsd(op) : 'none'}`;
    $('bt_' + k).style.color = pct > 0 ? UP : pct < 0 ? DOWN : '';
  }
  renderBot(); drawBotOnChart(); drawBotShapes();
}
// Lines/levels a bot draws on the chart (Trendlines: 1h/4h trendlines, Floors/Ceilings: 4h/daily levels, AMD: ranges and
// stop hunts) - only the bot whose tab is open, so you see exactly what that bot is judging and nothing else
let shapeSeries = [], shapeKey = '';
const SHAPE_COL = { ceiling: '#fb923c', floor: '#2dd4bf', amd: '#a78bfa', amd_hunt: '#f472b6',
                    resistance: '#fb923c', support: '#2dd4bf', broken: 'rgba(148,163,184,.7)' };
function drawBotShapes() {
  const cd = panelOn('drawings') && BOT_DRAW.has(botTab) && botsData && botsData[botTab] && botsData[botTab].coins
             && botsData[botTab].coins[coin] && botsData[botTab].coins[coin].drawings;
  const items = (cd && cd.items) || [];
  const key = botTab + JSON.stringify(items) + tf + coin + bars.length + (bars.length ? bars[0].time + bars[bars.length - 1].time : 0);
  if (key === shapeKey) return;
  shapeKey = key;
  shapeSeries.forEach(sr => chart.removeSeries(sr)); shapeSeries = [];
  if (!bars.length) return;
  const first = bars[0].time, last = bars[bars.length - 1].time, c = bars[bars.length - 1].close;
  // the price axis stretches to show the nearest floor below and ceiling above price (and AMD's levels); farther
  // levels are still drawn and appear when you scroll or zoom out
  const lv = items.filter(it => it.type === 'level');
  const below = lv.filter(it => it.price <= c).sort((x, y) => y.price - x.price)[0];
  const above = lv.filter(it => it.price > c).sort((x, y) => x.price - y.price)[0];
  for (const it of items) {
    let pts, col, fit;
    if (it.type === 'level') {
      col = SHAPE_COL[it.role] || SHAPE_COL.floor;
      pts = [{ time: first, value: it.price }, { time: last, value: it.price }];
      fit = it === below || it === above || String(it.role).startsWith('amd');
    } else {
      const slope = (it.p2 - it.p1) / (it.t2 - it.t1);
      const val = sec => it.p1 + slope * ((sec - OFF) * 1000 - it.t1);
      const i1 = barAt(it.t1 / 1000 + OFF), a = i1 < 0 ? first : bars[i1].time;
      if (a >= last) continue;                          // starts inside the newest candle (e.g. a 1h line on the daily chart)
      col = it.broken ? SHAPE_COL.broken : SHAPE_COL[it.kind] || SHAPE_COL.support;
      pts = [{ time: a, value: val(a) }, { time: last, value: val(last) }];
      fit = false;                                      // a sloped line can run far off; it never squeezes the candles
    }
    const sr = chart.addLineSeries({ color: col, lineWidth: it.type === 'level' || it.tf === '4h' ? 2 : 1.5,
      lineStyle: it.broken ? 2 : it.type === 'level' ? 1 : 0, priceLineVisible: false, lastValueVisible: true,
      crosshairMarkerVisible: false, title: it.label, ...(fit ? {} : { autoscaleInfoProvider: () => null }) });
    sr.setData(pts);
    shapeSeries.push(sr);
  }
}
function coinView(d) {                // this bot's per-coin view (status, RSI timing, checklist) for the chart's coin
  return Object.assign({}, d, (d.coins && d.coins[coin]) || {}, { status: d.status, coinStatus: d.coins && d.coins[coin] ? d.coins[coin].status : '' });
}
function renderBot() {
  const d = botsData && botsData[botTab];
  if (!d) return;
  const v = coinView(d);
  $('botstrat').textContent = BOT_STRAT[botTab] + ' ·';
  $('botstatus').textContent = d.enabled ? `${d.status} · ${coin}: ${v.coinStatus || '...'}` : d.status;
  $('botstatus').title = `trades BTC, ETH, SOL and ZEC from one account (up to ${d.max_open} open) · ` +
    COINS.map(c => `${c}: ${(d.coin_status && d.coin_status[c]) || '...'}`).join(' · ');
  $('botstatus').className = d.enabled ? 'on' : 'off';
  $('bottoggle').textContent = d.enabled ? 'pause' : 'resume';
  const st = d.stats;
  $('bk_eq').textContent = '$' + d.equity.toLocaleString(undefined, { maximumFractionDigits: 0 });
  $('bk_eq').className = d.equity >= d.start ? 'up' : 'down';
  const op = d.open.reduce((a, p) => a + (p.unrealized || 0), 0);
  $('bk_open').textContent = d.open.length ? fmtUsd(op) : '--';
  $('bk_open').className = d.open.length ? (op >= 0 ? 'up' : 'down') : '';
  $('bk_eq').title = d.open.length ? `$${(d.equity + op).toLocaleString(undefined, { maximumFractionDigits: 0 })} counting open trades` : '';
  $('bk_day').textContent = fmtUsd(d.pnl_today); $('bk_day').className = d.pnl_today >= 0 ? 'up' : 'down';
  $('bk_wr').textContent = st.trades ? st.win_rate.toFixed(0) + '%' : '--';
  $('bk_n').textContent = st.trades;
  const rg = v.gate && v.gate.range;                    // range mode: just a symbol (hover for the range)
  $('botrange').textContent = rg ? '↔' : '';
  $('botrange').title = rg ? `↔ Range mode: ${px(rg.bot)} – ${px(rg.top)} since ${timeShort(rg.since)} · the RSI turn needed is ${(v.gate.range_factor * 100).toFixed(0)}% of normal` : '';
  renderChecklist(v);
  if (!d.events) {                                      // this tab's details are on their way (just switched tabs)
    if (ckShow) $('botcheck').innerHTML = '<div class="dim" style="padding:3px 6px;font-size:10.5px">loading...</div>';
    $('botact').innerHTML = '';
  }
  const ev = (d.events || []).slice().reverse().slice(0, 8);
  $('botact').innerHTML = ev.length ? ev.map(e => `<div class="act ${e.kind}" title="${new Date(e.t).toLocaleString()}">
      <span class="tm">${clock(new Date(e.t))}</span><span class="cn">${e.coin}</span><span class="tx">${e.text}</span></div>`).join('')
    : '<div class="dim" style="padding:3px 6px;font-size:10.5px">nothing yet - entries, exits and skipped signals show up here</div>';
  const pdec = p => p.coin === coin ? DEC : (p.entry >= 1000 ? 0 : 2);
  // open trades: one short line each (entry/stop/target on hover; the full story is in the Trade journal)
  $('botopen').innerHTML = d.open.map(p => `<div class="brow pos" title="entry ${px(p.entry, pdec(p))} · stop ${px(p.stop, pdec(p))} · target ${px(p.target, pdec(p))} · click to view ${p.coin}" data-coin="${p.coin}" style="cursor:pointer">
      <span class="${p.side === 'long' ? 'up' : 'down'}">${p.side.toUpperCase()}</span><span>${p.coin} ${shortSetup(p.setup)}</span>
      <span class="dim">open</span>
      <span class="r ${p.unrealized >= 0 ? 'up' : 'down'}">${p.unrealized_r >= 0 ? '+' : ''}${p.unrealized_r.toFixed(2)}R</span></div>`).join('');
  $('botopen').querySelectorAll('[data-coin]').forEach(el => el.onclick = () => switchCoin(el.dataset.coin));
}
// "Looking for a trade": closed until you open it; then a drop-down picks ONE entry strategy and lists what it needs
let ckShow = localStorage.getItem('ckShow') === '1', ckPick = localStorage.getItem('ckPick') || '';
const ckEsc = s => String(s).replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
const ckId = card => `${card.setup}:${card.side || ''}`;
const ckName = card => card.title + (card.side && !card.title.includes(card.side) ? ' · ' + card.side : '');
function ckMet(card) { return card.checks.filter(x => x.ok === true).length; }
function toggleChecklist() {
  ckShow = !ckShow; localStorage.setItem('ckShow', ckShow ? '1' : '0');
  $('botcheck').dataset.key = ''; renderBot();
}
$('botchk_hdr').onclick = toggleChecklist;
function renderChecklist(d) {
  $('botchk_hdr').classList.toggle('open', ckShow);
  const c = d.checklist, box = $('botcheck');
  if (!c) $('botchk_when').textContent = coin;
  else $('botchk_when').textContent = `${coin} · ${clock(new Date(c.candle + 300000))}`;
  if (!ckShow) { if (box.innerHTML) box.innerHTML = ''; box.dataset.key = ''; return; }   // closed: nothing to build
  const note = t => { box.dataset.key = ''; box.innerHTML = `<div class="dim" style="padding:3px 6px;font-size:10.5px">${t}</div>`; };
  if (!c) return note(d.coinStatus && d.coinStatus !== 'starting' ? d.coinStatus : `appears after the next ${coin} 5m candle closes`);
  if (c.error) return note(`checklist unavailable: ${ckEsc(c.error)}`);
  if (!c.cards.length) return note('nothing to check yet');
  const cards = c.cards, ids = cards.map(ckId);
  if (!ids.includes(ckPick)) {                                      // default: the strategy closest to a signal
    const best = cards.slice().sort((a, b) => (b.ready - a.ready) || (ckMet(b) / b.checks.length - ckMet(a) / a.checks.length))[0];
    ckPick = ckId(best);
  }
  const key = d.key + coin + ids.join('|');
  if (box.dataset.key !== key) {                                    // build the drop-down once (not every 2s: it would close)
    box.dataset.key = key;
    box.innerHTML = `<select id="botpick">${cards.map(card => `<option value="${ckEsc(ckId(card))}"></option>`).join('')}</select><div id="botpickbody"></div>`;
    $('botpick').onchange = e => { ckPick = e.target.value; localStorage.setItem('ckPick', ckPick); renderBot(); };
  }
  const sel = $('botpick');
  cards.forEach((card, i) => { sel.options[i].textContent = `${ckName(card)} · ${ckMet(card)}/${card.checks.length}${card.ready ? ' ✓ signal' : ''}`; });
  sel.value = ckPick;
  const card = cards[ids.indexOf(ckPick)];
  $('botpickbody').innerHTML = card.checks.map(x => `<div class="cki"><b class="${x.ok === true ? 'ok' : x.ok === false ? 'no' : 'wait'}">${x.ok === true ? '✓' : x.ok === false ? '✗' : '•'}</b>
      <span>${ckEsc(x.name)}</span><em>${ckEsc(x.detail)}</em></div>`).join('');
}
function drawBotOnChart() {
  botLines.forEach(l => candles.removePriceLine(l)); botLines = [];
  if (!botsData || !bars.length) { candles.setMarkers([]); return; }
  const marks = [];
  const at = ms => { const i = barAt(ms / 1000 + OFF); return i >= 0 ? bars[i].time : null; };
  // arrows (entries/exits) and entry/stop/target lines: only the bot whose tab is open, so one bot's trades
  // never pile on another's (the copies trade the same setups; some move their stop/target)
  const d = panelOn('trades') ? botsData[botTab] : null;
  if (d) {
    const tag = BOT_TAG[botTab];
    for (const x of [...d.closed, ...d.open]) {
      if ((x.coin || 'BTC') !== coin) continue;          // only this chart's coin
      const te = at(x.entry_time);
      if (te !== null) marks.push({ time: te, position: x.side === 'long' ? 'belowBar' : 'aboveBar', shape: x.side === 'long' ? 'arrowUp' : 'arrowDown',
                                    color: x.side === 'long' ? UP : DOWN, text: `${tag} ${shortSetup(x.setup)} ${x.side === 'long' ? 'L' : 'S'}` });
      if (x.exit_time) {
        const tx = at(x.exit_time);
        if (tx !== null) marks.push({ time: tx, position: x.side === 'long' ? 'aboveBar' : 'belowBar', shape: 'circle',
                                      color: x.pnl >= 0 ? UP : DOWN, text: `${tag} ${x.r >= 0 ? '+' : ''}${x.r.toFixed(1)}R` });
      }
    }
  }
  for (const p of (d && d.open) || []) {
    if (p.coin !== coin) continue;
    const t2 = `${BOT_TAG[botTab]} ${shortSetup(p.setup)} ${p.side === 'long' ? 'L' : 'S'}`;
    botLines.push(candles.createPriceLine({ price: p.entry, color: '#e2e8f0', lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: `${t2} entry` }));
    botLines.push(candles.createPriceLine({ price: p.stop, color: DOWN, lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: `${t2} stop` }));
    botLines.push(candles.createPriceLine({ price: p.target, color: UP, lineWidth: 1, lineStyle: 1, axisLabelVisible: true, title: `${t2} target` }));
  }
  marks.sort((a, b) => a.time - b.time);
  candles.setMarkers(marks);
}
$('bottoggle').onclick = async () => { await fetch('/api/bot/toggle?id=' + botTab, { method: 'POST' }); tick(loadBot); };
$('botreset').onclick = async () => {
  const name = botsData && botsData[botTab] ? botsData[botTab].name : 'this bot';
  if (!confirm(`Reset ${name}'s paper account to $10,000 and clear its trade history?`)) return;
  await fetch('/api/bot/reset?id=' + botTab, { method: 'POST' }); tick(loadBot);
};

// ---------- coin picker: everything on the page follows the chosen coin (same browser tab) ----------
let coinList = [];
function renderCoinMenu() {
  $('coinbtn').textContent = `${coin} / USD ▾`;
  $('coinmenu').innerHTML = (coinList.length ? coinList : COINS.map(c => ({ coin: c }))).map(c => {
    const ch = c.change24h;
    return `<div class="coin ${c.coin === coin ? 'on' : ''}" data-coin="${c.coin}"><b>${c.coin}</b><span class="nm">${c.name || ''}</span>
      <span class="px">${c.price ? money(c.price, Math.max(c.decimals ?? 2, 2)) : '--'}</span>
      ${c.loading ? `<span class="ld">${c.loading}</span>` : c.open_trades ? `<span class="ot">${c.open_trades} open trade${c.open_trades > 1 ? 's' : ''}</span>` : '<span></span>'}
      <span class="ch ${ch >= 0 ? 'up' : 'down'}">${ch == null ? '' : (ch >= 0 ? '+' : '') + ch.toFixed(2) + '%'}</span></div>`;
  }).join('');
  $('coinmenu').querySelectorAll('[data-coin]').forEach(el => el.onclick = () => { $('coindd').classList.remove('open'); switchCoin(el.dataset.coin); });
}
async function loadCoins() {
  coinList = await getJSON('/api/coins');
  if (!$('coindd').classList.contains('open')) renderCoinMenu();
  else document.querySelectorAll('#coinmenu .px').forEach((el, k) => { const c = coinList[k]; if (c && c.price) el.textContent = money(c.price, Math.max(c.decimals ?? 2, 2)); });
}
function switchCoin(c) {
  if (!COINS.includes(c)) return;
  if (c === coin) { window.scrollTo({ top: 0 }); return; }
  coin = c; localStorage.setItem('coin', coin);
  const known = coinList.find(x => x.coin === coin);
  DEC = known && known.decimals !== undefined ? known.decimals : (coin === 'BTC' ? 0 : 2); applyPrecision();
  BUCKET = (known && known.bucket) || (coin === 'BTC' ? 25 : BUCKET);
  // clear everything that belonged to the previous coin, then load this one
  chartMsg = ''; lastLoading = null; lastCounts = {}; showCoinNote();
  bars = []; candles.setData([]); vol.setData([]); rsiLine.setData([]); deltaHist.setData([]); cvdLine.setData([]);
  oiLine.setData([]); fundHist.setData([]); liqShort.setData([]); liqLong.setData([]);
  futV = new Map(); spotV = new Map(); deltaMap = new Map(); cvdMap = new Map(); liqMap = new Map(); fundRows = []; oiRows = [];
  lastMid = null; firstLadder = true; heatZoomed = false; sessionKey = ''; lastSessions = []; drawSessions([]);
  TIERS = []; drawBigLines([]); renderLinesMenu();
  $('price').textContent = '--'; $('chg').textContent = '24h --'; $('ladder').innerHTML = ''; $('walls').innerHTML = '';
  $('oival').textContent = ''; $('oichg').textContent = ''; $('oimk').textContent = ''; $('legend').innerHTML = '';
  $('heatnote').textContent = 'loading...'; Plotly.purge('heatplot');
  renderCoinMenu(); renderBot(); renderOpenTrades(); window.scrollTo({ top: 0 }); tick(loadBot);
  refitPrices(); prefetchFutures();
  loadCandles(true).then(() => { refitPrices(); showRecent(); }).then(loadFutures);
  tick(loadSummary); tick(loadHeat); tick(loadLevels); drawBotOnChart(); drawBotShapes();
}

// ---------- data health: how fresh every source is, per coin ----------
const ago = ms => ms == null ? '--' : ms < 60000 ? Math.round(ms / 1000) + 's' : ms < 3600000 ? Math.round(ms / 60000) + 'm' : (ms / 3600000).toFixed(1) + 'h';
const lvl = (ms, ok, warn) => ms == null ? 'r' : ms <= ok ? 'g' : ms <= warn ? 'y' : 'r';
async function loadHealth() {
  if (!$('healthdd').classList.contains('open')) return;
  const h = await getJSON('/api/health');
  const fut = h.futures.state;
  $('healthmenu').innerHTML = `<table><tr><th>coin</th><th>candles</th><th>order books</th><th>futures delta (5m)</th>
      ${Object.keys(h.coins[0].bots).map(b => `<th>${b}</th>`).join('')}</tr>` + h.coins.map(c => {
    const bk = Object.entries(c.books), live = bk.filter(([, a]) => a <= 30000).length;
    const oldest = bk.length ? Math.max(...bk.map(([, a]) => a)) : null;
    const delta = c.delta_last == null ? null : h.now - (c.delta_last + 300000);
    const candles = c.loading ? `<span class="y">${c.loading}</span>` : c.candle_err ? `<span class="r">${c.candle_err}</span>`
      : `<span class="${lvl(c.candles_age, 20000, 60000)}">updated ${ago(c.candles_age)} ago</span><br><span style="color:var(--dim)">finished candles saved ${ago(c.saved_age)} ago</span>`;
    const books = bk.length ? `<span class="${live === bk.length ? 'g' : live ? 'y' : 'r'}">${live}/${c.book_exchanges} live</span><br><span style="color:var(--dim)">${bk.map(([n, a]) => `${n} ${ago(a)}`).join(' · ')}</span>` : '<span class="r">none yet</span>';
    const fd = fut !== 'ok' && fut !== 'checking' ? `<span class="r">${h.futures.message || fut}</span>`
      : !c.futures_markets ? `<span class="r">no markets on Coinalyze</span>`
      : `<span class="${lvl(delta, 120000, 420000)}">${c.delta_last ? 'up to the ' + clock(new Date(c.delta_last + 300000)) + ' close' : 'none yet'}</span><br><span style="color:var(--dim)">${c.futures_markets} markets</span>`;
    const bots = Object.values(c.bots).map(b => `<td><span class="${/waiting|skipped|no |rejected|downloading/.test(b.status) ? 'y' : 'g'}">${b.status}</span>${b.judged ? `<br><span style="color:var(--dim)">last judged: candle closing ${clock(new Date(b.judged + 300000))}</span>` : ''}</td>`).join('');
    return `<tr><td class="c">${c.coin}</td><td>${candles}</td><td>${books}</td><td>${fd}</td>${bots}</tr>`;
  }).join('') + `</table><div class="note">Bots judge each finished 5-minute candle a few seconds after it closes (once the exchange has finalized it);
    Project also waits for that candle's futures delta, which Coinalyze delivers ~40-60s after the close. Exits are checked against
    live prices every 2 seconds. The coin on screen refreshes every 2s, the others every 15s.</div>` + dataCheckBox(h) + backupBox(h);
  const b = document.getElementById('dcrun');
  if (b) b.onclick = e => { e.stopPropagation(); b.disabled = true; b.textContent = 'checking...'; getJSON('/api/datacheck/run').then(() => setTimeout(() => tick(loadHealth), 1500)); };
  const bb = document.getElementById('bkrun');
  if (bb) bb.onclick = e => { e.stopPropagation(); bb.disabled = true; bb.textContent = 'backing up...'; getJSON('/api/backup/run').then(() => setTimeout(() => tick(loadHealth), 1500)); };
}
// the daily data backup (zip on this PC + copy in OneDrive)
function backupBox(h) {
  const d = h.backup || {}, s = d.status;
  const when = t => (new Date(t).toDateString() === new Date().toDateString() ? '' : new Date(t).toLocaleDateString([], { month: 'short', day: 'numeric' }) + ' ') + clock(new Date(t));
  const btn = `<button id="bkrun" ${d.running || (s && h.now - s.at < 60000) ? 'disabled' : ''}>${d.running ? 'backing up...' : 'back up now'}</button>`;
  let msg;
  if (d.running) msg = '<span class="dim">backing up...</span>';
  else if (!s) msg = `<span class="dim">no backup yet - the first one runs ~10 min after start, then every ${d.every_h || 24}h</span>`;
  else if (!s.ok) msg = `<span class="r">failed ${when(s.at)}: ${s.error || 'unknown error'}</span>`;
  else msg = `<span class="${s.cloud_file ? 'g' : 'y'}">${s.cloud_file ? 'up to date in OneDrive' : 'up to date on this PC only'}</span>`
    + `<span class="dim">${when(s.at)} · ${s.copied != null ? s.copied + ' new/changed file' + (s.copied === 1 ? '' : 's') + ' (' + s.copied_mb + ' MB) · ' : ''}${s.mb} MB in total${s.history_mb ? ' + ' + s.history_mb + ' MB of previous versions' : ''}${s.skipped ? ' · ' + s.skipped + ' file(s) skipped (busy)' : ''}${s.cloud_error ? ' · ' + s.cloud_error : ''}</span>`
    + (s.space_note ? `<span class="y">${s.space_note}</span>` : '');
  return `<div id="bkbox"><b>Backup</b>${msg}${btn}</div>`;
}
// the interval data check: problems in the data the bots trade on
function dataCheckBox(h) {
  const d = h.datacheck || {}, r = d.report;
  const btn = `<button id="dcrun" ${d.running || (r && h.now - r.at < 60000) ? 'disabled' : ''}>${d.running ? 'checking...' : 'check now'}</button>`;
  if (!r) return `<div id="dcbox"><div class="dch"><b>Data check</b><span class="dim">${d.running ? 'running...' : 'first check runs ~3 min after start, then every 30 min'}</span>${btn}</div></div>`;
  const c = r.counts, probs = c.warn + c.bad;
  const head = probs ? `<span class="${c.bad ? 'r' : 'y'}">${[c.bad ? c.bad + ' problem' + (c.bad > 1 ? 's' : '') : '', c.warn ? c.warn + ' warning' + (c.warn > 1 ? 's' : '') : ''].filter(Boolean).join(', ')}</span>`
                     : `<span class="g">all clear</span>`;
  const rows = r.issues.map(i => `<div class="dci ${i.level}"><span class="lv">${i.level === 'bad' ? 'problem' : i.level === 'warn' ? 'warning' : 'note'}</span><span>${i.coin}</span><span>${i.area}</span><span>${i.text}</span></div>`).join('');
  return `<div id="dcbox"><div class="dch"><b>Data check</b>${head}<span class="dim">ran ${clock(new Date(r.at))} · next ${clock(new Date(r.next_at))}${c.info ? ' · ' + c.info + ' note' + (c.info > 1 ? 's' : '') : ''}</span>${btn}</div>
    ${rows ? `<div class="dcl">${rows}</div>` : '<div class="dim" style="color:var(--dim)">nothing to report - candles, prices, order books, futures delta and open trades all look right</div>'}</div>`;
}

// ---------- open trades, every bot and coin (below the terminal) ----------
let openData = null;
const heldTxt = ms => { const m = Math.max(0, Math.round(ms / 60000)); return m < 60 ? m + 'm' : m < 1440 ? (m / 60).toFixed(1) + 'h' : (m / 1440).toFixed(1) + 'd'; };
function renderOpenTrades() {
  if (!openData) return;
  const rows = openData.rows;
  $('otcount').textContent = rows.length;
  const tot = rows.reduce((a, r) => a + r.unrealized, 0);
  $('otsum').innerHTML = rows.length
    ? `${rows.length} open · unrealized <span class="${tot >= 0 ? 'up' : 'down'}">${fmtUsd(tot)}</span> · ` +
      Object.values(botsData || {}).map(b => `${b.name}: ${b.open.length}/${b.max_open} open, exposure ${money(b.exposure, 0)} (max ${b.max_leverage}x)`).join(' · ')
    : '';
  if (!rows.length) { $('ottable').innerHTML = '<tr><td class="otempty">No open trades right now - both bots are watching BTC, ETH, SOL and ZEC.</td></tr>'; return; }
  const d = r => r.decimals ?? (r.entry >= 1000 ? 0 : 2);
  $('ottable').innerHTML = `<tr><th>bot</th><th>coin</th><th>setup</th><th>side</th><th>opened</th><th>held</th><th>entry</th><th>now</th>
      <th>stop</th><th>target</th><th>size</th><th>P&L</th><th>R</th><th></th></tr>` + rows.map(r => `
    <tr class="row ${r.coin === coin ? 'cur' : ''}" data-coin="${r.coin}" title="${reasonTxt(r.reasons)}">
      <td class="t">${r.bot_name}</td><td class="t"><span class="coin">${r.coin}</span></td><td class="t">${shortSetup(r.setup)}</td>
      <td class="t ${r.side === 'long' ? 'up' : 'down'}">${r.side.toUpperCase()}</td><td class="t">${timeShort(r.entry_time)}</td>
      <td>${heldTxt(openData.now - r.entry_time)}</td><td>${px(r.entry, d(r))}</td><td>${r.price ? px(r.price, d(r)) : '--'}</td>
      <td class="down">${px(r.stop, d(r))}</td><td class="up">${px(r.target, d(r))}</td><td>${fmtSize(r.qty)}</td>
      <td class="${r.unrealized >= 0 ? 'up' : 'down'}">${fmtUsd(r.unrealized)}</td>
      <td class="${r.unrealized_r >= 0 ? 'up' : 'down'}">${r.unrealized_r >= 0 ? '+' : ''}${r.unrealized_r.toFixed(2)}R</td>
      <td class="t"><a href="/journal" target="_blank" rel="noopener" title="full story in the trade journal">journal ↗</a></td></tr>`).join('');
  $('ottable').querySelectorAll('tr.row').forEach(tr => tr.onclick = e => { if (e.target.closest('a')) return; switchCoin(tr.dataset.coin); });
}
async function loadOpen() { openData = await getJSON('/api/open'); renderOpenTrades(); }

// ---------- VWAP + bands on the chart (what VWAP Reversion trades off) ----------
const vwapSeries = [
  chart.addLineSeries({ color: '#fbbf24', lineWidth: 2, priceLineVisible: false, lastValueVisible: true, crosshairMarkerVisible: false, title: 'VWAP', autoscaleInfoProvider: () => null }),
  chart.addLineSeries({ color: 'rgba(251,191,36,.55)', lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null }),
  chart.addLineSeries({ color: 'rgba(251,191,36,.55)', lineWidth: 1, lineStyle: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null }),
  chart.addLineSeries({ color: 'rgba(251,191,36,.25)', lineWidth: 1, lineStyle: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null }),
  chart.addLineSeries({ color: 'rgba(251,191,36,.25)', lineWidth: 1, lineStyle: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null }),
];
let vwapKey = '';
function drawVwap(force) {
  const on = panelOn('vwap') && !dailyTf() && bars.length;
  const key = on ? `${tf}|${bars.length}|${bars[bars.length - 1].close}|${spotV.get(bars[bars.length - 1].time)}` : 'off';
  if (!force && key === vwapKey) return;
  vwapKey = key;
  if (!on) { vwapSeries.forEach(s => s.setData([])); return; }
  // same maths as VWAP Reversion: daily VWAP from 00:00 UTC, volume-weighted standard deviation bands (+/-2, +/-3)
  const out = [[], [], [], [], []];
  let day = null, sw = 0, swp = 0, swp2 = 0;
  for (const b of bars) {
    const d = Math.floor(b.time / 86400);
    if (d !== day) { day = d; sw = swp = swp2 = 0; out.forEach(o => o.push({ time: b.time })); }   // gap at each reset
    const tp = (b.high + b.low + b.close) / 3, w = Math.max(spotV.get(b.time) || 0, 1e-9);
    sw += w; swp += tp * w; swp2 += w * tp * tp;
    const v = swp / sw, sd = Math.sqrt(Math.max(swp2 / sw - v * v, 0));
    const vals = [v, v + 2 * sd, v - 2 * sd, v + 3 * sd, v - 3 * sd];
    vals.forEach((x, k) => { const arr = out[k]; if (arr.length && arr[arr.length - 1].time === b.time) arr[arr.length - 1] = { time: b.time, value: x }; else arr.push({ time: b.time, value: x }); });
  }
  out.forEach((o, k) => vwapSeries[k].setData(o));
}
setInterval(() => drawVwap(false), 5000);

// ---------- resizable layout: drag the gutters between chart / heatmap / side column ----------
(() => {
  const root = document.documentElement;
  let sizes = loadPref('layoutSizes', {});
  const apply = () => {
    if (sizes.side) root.style.setProperty('--side-w', sizes.side + 'px'); else root.style.removeProperty('--side-w');
    if (sizes.heat) root.style.setProperty('--heat-h', sizes.heat + 'px'); else root.style.removeProperty('--heat-h');
  };
  let raf = 0;
  const relayout = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(() => { try { Plotly.Plots.resize('heatplot'); } catch (e) {} }); };
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  function drag(el, onMove) {
    el.addEventListener('pointerdown', e => {
      el.setPointerCapture(e.pointerId); el.classList.add('drag'); document.body.classList.add('dragging');
      const move = ev => { onMove(ev); apply(); relayout(); };
      const up = () => { el.removeEventListener('pointermove', move); el.removeEventListener('pointerup', up);
                         el.classList.remove('drag'); document.body.classList.remove('dragging'); savePref('layoutSizes', sizes); relayout(); };
      el.addEventListener('pointermove', move); el.addEventListener('pointerup', up);
    });
    el.addEventListener('dblclick', () => { sizes = {}; savePref('layoutSizes', sizes); apply(); relayout(); });
  }
  drag($('vg'), ev => { sizes.side = Math.round(clamp(window.innerWidth - ev.clientX - 12, 240, Math.min(760, window.innerWidth * 0.5))); });
  drag($('hg'), ev => { sizes.heat = Math.round(clamp(window.innerHeight - ev.clientY - 12, 110, window.innerHeight * 0.7)); });
  apply();
})();

// ---------- panels: every indicator/panel can be switched on or off (remembered) ----------
// To add a new indicator later: add one entry here with what to do when it's turned on/off.
const PANELS = [
  { id: 'volume',   label: 'Volume',      apply: on => vol.applyOptions({ visible: on }) },
  { id: 'futvol',   label: '+ Futures volume', apply: () => { rebuildVol(); if (bars.length && !hovering) legendForLast(); } },
  { id: 'rsi',      label: 'RSI',         apply: on => { $('rsi').classList.toggle('off', !on); updateAxes(); if (on) syncRange(rsiChart); } },
  { id: 'delta',    label: 'Buy/sell delta', apply: on => { $('delta').classList.toggle('off', !on); updateAxes(); if (on) syncRange(deltaChart); } },
  { id: 'oi',       label: 'Open interest', apply: on => { $('oi').classList.toggle('off', !on); updateAxes();
                                                           if (on) { syncRange(oiChart); tick(loadOI); } } },
  { id: 'funding',  label: 'Funding rate', apply: on => { $('funding').classList.toggle('off', !on); updateAxes();
                                                          if (on) { syncRange(fundChart); tick(loadFunding); } } },
  { id: 'liq',      label: 'Liquidations', apply: on => { $('liq').classList.toggle('off', !on); updateAxes();
                                                          if (on) { syncRange(liqChart); tick(loadLiq); } } },
  { id: 'sessions', label: 'Session highs/lows', apply: () => { sessionKey = ''; drawSessions(lastSessions); } },
  { id: 'heat',     label: 'Heatmap',     apply: on => { document.body.classList.toggle('no-heat', !on);
                                                         if (on) setTimeout(() => { Plotly.Plots.resize('heatplot'); tick(loadHeat); }, 50); } },
  { id: 'vwap',     label: 'VWAP + bands', apply: () => drawVwap(true) },
  { id: 'trades',   label: "Open bot tab's trades", apply: () => drawBotOnChart() },
  { id: 'drawings', label: "Open bot tab's lines (trendlines, floors, AMD)", apply: () => { shapeKey = ''; drawBotShapes(); } },
  { id: 'bot',      label: 'Paper bots',   apply: on => { $('botsec').classList.toggle('off', !on); sideLayout(); } },
  { id: 'walls',    label: 'Walls',       apply: on => { $('wallsec').classList.toggle('off', !on); sideLayout(); } },
  { id: 'book',     label: 'Order book',  apply: on => { $('booksec').classList.toggle('off', !on); sideLayout(); } },
];
const panelState = (() => { try { return JSON.parse(localStorage.getItem('panels')) || {}; } catch (e) { return {}; } })();
const PANEL_OFF = new Set();             // panels that start hidden
function panelOn(id) { return id in panelState ? panelState[id] !== false : !PANEL_OFF.has(id); }
function sideLayout() { document.body.classList.toggle('no-side', !panelOn('walls') && !panelOn('book') && !panelOn('bot')); }
function setPanel(id, on) {
  panelState[id] = on;
  try { localStorage.setItem('panels', JSON.stringify(panelState)); } catch (e) {}
  const cb = document.querySelector(`#panelsmenu input[data-p="${id}"]`);
  if (cb) cb.checked = on;
  PANELS.find(p => p.id === id).apply(on);
  const n = PANELS.filter(p => panelOn(p.id)).length;
  $('panelsbtn').textContent = `Panels ${n}/${PANELS.length} ▾`;
}
(() => {                                  // build the Panels menu: chart indicators, then layout panels
  const groups = [['On the chart', ['volume', 'futvol', 'sessions', 'vwap', 'drawings', 'trades']], ['Indicator panels', ['rsi', 'delta', 'oi', 'funding', 'liq']],
                  ['Layout', ['bot', 'heat', 'walls', 'book']]];
  $('panelsmenu').innerHTML = groups.map(([title, ids]) => `<div class="sec">${title}</div>` + ids.map(id => {
    const p = PANELS.find(x => x.id === id);
    return `<label><input type="checkbox" data-p="${p.id}"> ${p.label}</label>`;
  }).join('')).join('') + `<div class="row"><button data-all="1">show all</button></div>`;
  $('panelsmenu').querySelectorAll('input').forEach(cb => cb.onchange = () => setPanel(cb.dataset.p, cb.checked));
  $('panelsmenu').querySelector('[data-all]').onclick = () => PANELS.forEach(p => setPanel(p.id, true));
})();
document.querySelectorAll('[data-close]').forEach(x => x.onclick = () => setPanel(x.dataset.close, false));
PANELS.forEach(p => setPanel(p.id, panelOn(p.id)));
renderLinesMenu();

// ---------- refresh loop ----------
async function tick(fn) { try { await fn(); } catch (e) { $('status').classList.remove('live'); $('stxt').textContent = 'reconnecting...'; } }
const busy = new Set();                  // timed refreshes: one still waiting for the terminal isn't asked for again, so
function poll(fn) {                      // requests can't pile up in front of the chart's own when the terminal is busy
  if (busy.has(fn)) return;
  busy.add(fn);
  tick(fn).finally(() => busy.delete(fn));
}
renderCoinMenu(); renderLinesMenu();
tick(loadCoins); setInterval(() => poll(loadCoins), 5000);
tick(loadOpen); setInterval(() => poll(loadOpen), 2000);
setInterval(() => poll(loadHealth), 3000);
prefetchFutures(); loadCandles(true).then(showRecent).then(loadFutures);
setInterval(() => { poll(loadFutVol); poll(loadLiq); poll(loadFunding); }, 15000);
tick(loadBot); setInterval(() => poll(loadBot), 2000);
const loadOIlive = () => loadOI(false), loadCandlesLive = () => loadCandles(false);
setInterval(() => poll(loadOIlive), 5000);
tick(loadSummary); tick(loadHeat);
setInterval(() => poll(loadSummary), 1500);
setInterval(() => poll(loadCandlesLive), 2000);
setInterval(() => poll(loadHeat), 15000);
tick(loadLevels); setInterval(() => poll(loadLevels), 30000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except SystemExit as e:
        if e.code not in (None, 0):
            print(f"\n{e.code}")
    except Exception:
        print("\nSomething went wrong. Copy everything below and send it to Claude:\n")
        traceback.print_exc()
    input("\nPress Enter to close this window...")
