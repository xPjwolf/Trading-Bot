"""
Data check: looks for problems in the data the bots trade on.

Inside the terminal it runs every 30 minutes (first run ~3 minutes after start). It only reads what the terminal
already has in memory and on disk: no exchange or Coinalyze requests, and it writes one small report
(data/data_check.json, overwritten each run). Results show in the Data health panel (click the live dot).

You can also run it on its own (reads your saved files only):   python data_check.py
On its own it also opens every finished data file to find any a crash left damaged; to set those aside so they
download / rebuild again:   python data_check.py --repair   (moves them to data/damaged/, deletes nothing you need)

What it checks, per coin:
  candles      duplicates, out of order, misaligned times, impossible prices (high below close etc.),
               missing candles (gaps), stale (stopped updating), timeframes disagreeing with each other
               (5m vs 1m, 15m vs 5m), and unusually large candles
  prices       every exchange's live price against the others, and the chart price against the order books
  order books  each exchange still updating
  futures      5m candles in the last 24h with no buy/sell delta (Project can't judge those), impossible values
  bots         open trades whose stop or target has been passed without the trade closing
"""
import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPORT = HERE / "data" / "data_check.json"

EVERY_S = 30 * 60          # how often the terminal runs it
FIRST_RUN_S = int(os.environ.get("DC_FIRST", 180))   # first run after start (once downloads are under way)

LEVELS = ["ok", "info", "warn", "bad"]          # info = worth knowing, warn = could affect the bots, bad = will
MIN = 60_000
TF_MS = {"1m": MIN, "5m": 5 * MIN, "15m": 15 * MIN, "30m": 30 * MIN, "1h": 60 * MIN, "4h": 240 * MIN,
         "1d": 1440 * MIN, "1w": 10080 * MIN}
WEEK_OFFSET = 4 * 86_400_000                      # weekly candles start Monday 00:00 UTC
GAP_WINDOW = {"1m": 1, "5m": 7, "15m": 60, "30m": 60, "1h": 90, "4h": 180, "1d": 365}   # days back to look for gaps
CHECK_TFS = ["1m", "5m", "15m", "1h", "4h", "1d"]


def known_gaps(symbol, tf, data_dir=None, exchange_id="coinbase"):
    """Holes the exchange confirmed it has no candles for (written by fetch_candles to data/candle_gaps.json):
    [(first_missing, last_missing)]."""
    try:
        rows = json.loads((Path(data_dir or HERE / "data") / "candle_gaps.json").read_text())
        return [(int(r[0]), int(r[1])) for r in rows.get(f"{exchange_id} {symbol} {tf}", [])]
    except Exception:
        return []


def _issue(out, coin, area, level, text):
    out.append(dict(coin=coin, area=area, level=level, text=text))


def _plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _closed(df, tf, now_ms):
    return df[df["timestamp"] + TF_MS[tf] <= now_ms]


def check_candles(coin, frames, now_ms, loading=False, gaps=None):
    """frames: {timeframe: DataFrame[timestamp, open, high, low, close, volume]} (forming candle may be included).
    gaps: {timeframe: [(first_missing, last_missing)]} holes the exchange confirmed it has no candles for
    (fetch_candles.known_gaps) - listed as an outage on the exchange's side, not as a problem."""
    out = []
    if loading:
        _issue(out, coin, "candles", "info", "still downloading history - checked next run")
        return out
    for tf in CHECK_TFS:
        df = frames.get(tf)
        if df is None or not len(df):
            _issue(out, coin, "candles", "warn", f"no {tf} candles")
            continue
        ms = TF_MS[tf]
        ts = df["timestamp"].astype("int64").to_numpy()
        # 1. duplicates / order / alignment
        dup = int(len(ts) - len(np.unique(ts)))
        if dup:
            _issue(out, coin, "candles", "bad", f"{tf}: {_plural(dup, 'duplicate candle')}")
        back = int((np.diff(ts) <= 0).sum()) - dup
        if back > 0:
            _issue(out, coin, "candles", "bad", f"{tf}: candles out of time order ({back} places)")
        off = WEEK_OFFSET if tf == "1w" else 0
        mis = int(((ts - off) % ms != 0).sum())
        if mis:
            _issue(out, coin, "candles", "bad", f"{tf}: {_plural(mis, 'candle')} not on the {tf} grid")
        # 2. impossible prices
        o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        badpx = (~np.isfinite(o) | ~np.isfinite(h) | ~np.isfinite(l) | ~np.isfinite(c) | (l <= 0)
                 | (h + 1e-9 < np.maximum(o, c)) | (l - 1e-9 > np.minimum(o, c)))
        if badpx.any():
            first = pd.to_datetime(int(ts[np.argmax(badpx)]), unit="ms").strftime("%b %d %H:%M UTC")
            _issue(out, coin, "candles", "bad", f"{tf}: {_plural(int(badpx.sum()), 'candle')} with impossible prices "
                                                f"(e.g. high below close), first at {first}")
        # 3. stale
        closed = _closed(df, tf, now_ms)
        if len(closed):
            last_close = int(closed["timestamp"].iloc[-1]) + ms
            late = now_ms - last_close
            if tf in ("1m", "5m", "15m") and late > ms + 3 * MIN:
                _issue(out, coin, "candles", "bad", f"{tf}: stopped updating - newest finished candle closed "
                                                    f"{late // MIN} min ago")
        # 4. gaps in the recent window
        if tf in GAP_WINDOW and len(closed) > 1:
            start = max(int(closed["timestamp"].iloc[0]), now_ms - GAP_WINDOW[tf] * 86_400_000)
            start = (start - off) // ms * ms + off + ms
            end = int(closed["timestamp"].iloc[-1])
            have = set(int(t) for t in closed["timestamp"] if start <= t <= end)
            expect = (end - start) // ms + 1
            if expect > 0:
                miss = sorted(set(range(start, end + 1, ms)) - have)
                known = [(a, b) for a, b in (gaps or {}).get(tf, [])]
                outage = [t for t in miss if any(a <= t <= b for a, b in known)]
                if outage:
                    miss = [t for t in miss if not any(a <= t <= b for a, b in known)]
                    where = ", ".join(f"{pd.to_datetime(a, unit='ms').strftime('%b %d %H:%M')}-"
                                      f"{pd.to_datetime(b + ms, unit='ms').strftime('%H:%M')} UTC"
                                      for a, b in known if any(a <= t <= b for t in outage))
                    _issue(out, coin, "candles", "info",
                           f"{tf}: {_plural(len(outage), 'candle')} Coinbase itself has no data for ({where}) - an outage "
                           f"on the exchange's side, nothing to download")
                if miss:
                    runs, run = [], 1
                    for a, b in zip(miss, miss[1:]):
                        if b - a == ms:
                            run += 1
                        else:
                            runs.append(run); run = 1
                    runs.append(run)
                    worst = max(runs)
                    where = pd.to_datetime(miss[0], unit="ms").strftime("%b %d %H:%M UTC")
                    span = f"last {GAP_WINDOW[tf]} day{'s' if GAP_WINDOW[tf] > 1 else ''}"
                    if tf == "1m" and len(miss) <= 0.02 * expect and worst < 10:
                        _issue(out, coin, "candles", "info",
                               f"1m: {_plural(len(miss), 'minute')} with no candle in the {span} (longest {worst}) - "
                               f"usually minutes with no trades on the exchange")
                    else:
                        lvl = "warn" if tf in ("5m", "15m", "1m") else "info"
                        _issue(out, coin, "candles", lvl,
                               f"{tf}: {_plural(len(miss), 'missing candle')} in the {span} "
                               f"(longest gap {_plural(worst, 'candle')}, first {where})")
        # 5. unusually large candles (could be real - shown as a note)
        if tf in ("5m", "15m") and len(closed) > 300:
            rng = (closed["high"] - closed["low"]).to_numpy(dtype=float)
            recent = rng[-288:]
            med = np.median(rng[-2000:])
            big = int((recent > 15 * med).sum()) if med > 0 else 0
            if big:
                _issue(out, coin, "candles", "info", f"{tf}: {_plural(big, 'candle')} in the last day over 15x the usual "
                                                     f"size - check it was a real move, not a bad print")
    # 6. timeframes agree with each other (bigger candle = its smaller candles combined)
    for big, small, days in (("5m", "1m", 1), ("15m", "5m", 3)):
        b, s = frames.get(big), frames.get(small)
        if b is None or s is None or not len(b) or not len(s):
            continue
        bm, sm = TF_MS[big], TF_MS[small]
        lo = max(int(s["timestamp"].min()), now_ms - days * 86_400_000) // bm * bm + bm
        sc = _closed(s, small, now_ms)
        sc = sc[sc["timestamp"] >= lo].copy()
        if not len(sc):
            continue
        sc["b"] = sc["timestamp"] // bm * bm
        g = sc.groupby("b").agg(h=("high", "max"), l=("low", "min"), c=("close", "last"), n=("close", "size"))
        g = g[g["n"] == bm // sm]                                     # only fully covered candles
        bc = _closed(b, big, now_ms).set_index("timestamp")
        j = g.join(bc[["high", "low", "close"]], how="inner")
        if len(j) < 20:
            continue
        tol = j["close"].abs() * 0.0005                               # 0.05%
        off_c = (j["c"] - j["close"]).abs() > tol
        off_hl = ((j["h"] - j["high"]).abs() > 2 * tol) | ((j["l"] - j["low"]).abs() > 2 * tol)
        share = float((off_c | off_hl).mean())
        if share > 0.02:
            _issue(out, coin, "candles", "warn",
                   f"{big} candles disagree with the {small} candles they're made of ({share:.0%} of the last "
                   f"{days * 24}h) - the exchange may have revised them after they were saved")
    return out


def check_prices(coin, books, last_close, now_ms, names=None):
    """books: {exchange_id: {"mid": float, "ts": ms}}; last_close: chart price (or None)."""
    out, names = [], names or {}
    live = {k: v["mid"] for k, v in books.items() if v.get("mid") and now_ms - v["ts"] < 60_000}
    for k, v in books.items():
        age = (now_ms - v["ts"]) / 1000
        if age > 300:
            _issue(out, coin, "order books", "bad", f"{names.get(k, k)} order book stopped updating ({age / 60:.0f} min ago)")
        elif age > 60:
            _issue(out, coin, "order books", "warn", f"{names.get(k, k)} order book is {age:.0f}s old")
    if len(live) >= 2:
        med = float(np.median(list(live.values())))
        for k, mid in live.items():
            d = abs(mid / med - 1)
            if d > 0.01:
                _issue(out, coin, "prices", "bad", f"{names.get(k, k)} price {mid:,.4g} is {d:.1%} away from the other exchanges")
            elif d > 0.003:
                _issue(out, coin, "prices", "warn", f"{names.get(k, k)} price is {d:.2%} away from the other exchanges")
        if last_close:
            d = abs(last_close / med - 1)
            if d > 0.005:
                _issue(out, coin, "prices", "warn", f"chart price is {d:.2%} away from the order books "
                                                    f"(candles may be lagging)")
    return out


def check_futures(coin, vol5, candles5, now_ms, has_markets=True):
    """vol5: [[t, total, buy], ...] (Coinalyze 5m). Counts finished 5m candles in the last 24h with no delta."""
    out = []
    if not has_markets:
        _issue(out, coin, "futures", "info", "no futures markets on Coinalyze - Project trades price only here")
        return out
    if vol5:
        v = np.array([[r[1], r[2]] for r in vol5[-2000:]], dtype=float)
        badv = int(((v[:, 1] < -1e-9) | (v[:, 1] > v[:, 0] * 1.0001 + 1e-9) | ~np.isfinite(v).all(axis=1)).sum())
        if badv:
            _issue(out, coin, "futures", "bad", f"{_plural(badv, 'futures bar')} with impossible values "
                                                f"(buy volume above total volume)")
    if candles5 is None or not len(candles5):
        return out
    have = {int(r[0]) for r in vol5} if vol5 else set()
    # finished candles from the last 24h, skipping the newest 2 (their delta arrives ~40-60s after the close)
    c = candles5[(candles5["timestamp"] + 300_000 <= now_ms - 10 * MIN) &
                 (candles5["timestamp"] >= now_ms - 86_400_000)]
    if have:
        c = c[c["timestamp"] >= min(have)]                  # only since futures history starts
    if not len(c):
        return out
    miss = [int(t) for t in c["timestamp"] if int(t) not in have]
    share = len(miss) / len(c)
    if miss:
        where = pd.to_datetime(miss[-1], unit="ms").strftime("%b %d %H:%M UTC")
        lvl = "info" if share <= 0.02 else "warn"
        _issue(out, coin, "futures", lvl, f"{len(miss)} of {len(c)} finished 5m candles in the last 24h have no futures "
                                          f"delta (newest {where}) - Project skips those")
    return out


def check_exits(coin, open_trades, price, slip_pct=0.1):
    """open_trades: [{side, stop, target, ...}] for this coin; price: current live price."""
    out = []
    if not price:
        return out
    for t in open_trades:
        tol = price * slip_pct / 100
        if t["side"] == "long" and (price < t["stop"] - tol or price > t["target"] + tol) or \
           t["side"] == "short" and (price > t["stop"] + tol or price < t["target"] - tol):
            _issue(out, coin, "bots", "bad", f"{t.get('bot', 'a bot')} {t['side']} from {t['entry']:,.4g}: price "
                                             f"{price:,.4g} is past its stop/target but the trade is still open")
    return out


def summarize(issues, now_ms, took_s):
    worst = max((LEVELS.index(i["level"]) for i in issues), default=0)
    counts = {lvl: sum(1 for i in issues if i["level"] == lvl) for lvl in LEVELS[1:]}
    order = sorted(issues, key=lambda i: (-LEVELS.index(i["level"]), i["coin"], i["area"]))
    return dict(at=now_ms, next_at=now_ms + EVERY_S * 1000, took_s=round(took_s, 2), worst=LEVELS[worst],
                counts=counts, issues=order)


def save(report):
    try:
        REPORT.parent.mkdir(exist_ok=True)
        tmp = REPORT.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, indent=1))
        atomic_replace(tmp, REPORT)
    except OSError:
        pass


def describe(report):
    c = report["counts"]
    if not c["warn"] and not c["bad"]:
        return "all clear" + (f" ({_plural(c['info'], 'note')})" if c["info"] else "")
    parts = [f"{c['bad']} problem{'s' if c['bad'] != 1 else ''}" if c["bad"] else "",
             f"{c['warn']} warning{'s' if c['warn'] != 1 else ''}" if c["warn"] else ""]
    return ", ".join(p for p in parts if p)


# ---------------- saved files that can't be read ----------------

DAMAGED = HERE / "data" / "damaged"
FUTURES_FOLDERS = ("open_interest", "futures_volume", "liquidations", "funding")


def _hour_now(now_ms):
    return pd.to_datetime(now_ms, unit="ms").strftime("%Y-%m-%d_%H")


def saved_files(data_dir, now_ms):
    """Every finished data file: (kind, path). The order-book file for the hour being recorded is left out."""
    data_dir = Path(data_dir)
    out = [("candles", f) for f in sorted(data_dir.glob("*.parquet"))]
    for folder in FUTURES_FOLDERS:
        out += [("futures", f) for f in sorted((data_dir / folder).glob("*.parquet"))]
    out += [("futures", f) for f in sorted((data_dir / "futures").glob("*/*/*.parquet"))]
    now_hour = _hour_now(now_ms)
    for d in sorted((data_dir / "orderbook").glob("*")):
        if d.is_dir():
            kind = "book summary" if d.name.endswith("_5m") else "order book"
            out += [(kind, f) for f in sorted(d.glob("*.parquet")) if f.stem < now_hour]
    return out


def check_files(data_dir, now_ms):
    """Open the footer of every finished data file (fast: no data is loaded). A file cut short by a crash or power
    cut fails here. Returns (issues, damaged) where damaged = [(kind, path)]."""
    import pyarrow.parquet as pq
    out, damaged = [], []
    for kind, f in saved_files(data_dir, now_ms):
        try:
            if f.stat().st_size == 0:
                raise ValueError("empty file")
            pq.read_metadata(f)
        except Exception as e:
            damaged.append((kind, f))
            _issue(out, "all", "files", "warn" if kind == "book summary" else "bad",
                   f"{kind} file {f.relative_to(data_dir)} can't be read ({type(e).__name__})")
    return out, damaged


def repair_files(data_dir, damaged, say=print):
    """Move damaged files out of the way so they are rebuilt. Nothing is deleted except the order-book 5-minute
    summaries, which the terminal re-makes by itself from the raw hour files. Everything else goes to
    data/damaged/ (candles and futures data then download again; a raw order-book hour can't be re-recorded)."""
    data_dir = Path(data_dir)
    moved = []
    for kind, f in damaged:
        try:
            if kind == "book summary":
                f.unlink()
                say(f"  removed {f.relative_to(data_dir)} (the terminal rebuilds it)")
            else:
                dest = data_dir / "damaged" / f.relative_to(data_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                f.replace(dest)
                say(f"  moved {f.relative_to(data_dir)} -> damaged/ "
                    f"({'downloads again' if kind in ('candles', 'futures') else 'that hour is lost'})")
            moved.append(f)
        except OSError as e:
            say(f"  couldn't move {f.name} ({type(e).__name__}) - close the terminal and run again")
    return moved


IV_MS = {"1min": MIN, "5min": 5 * MIN, "1hour": 60 * MIN, "daily": 1440 * MIN}


def check_futures_files(data_dir):
    """Inside each saved futures file: one row per market and time, times on the bar grid, no blank/infinite
    numbers. (The collector removes repeats itself on its next save; this shows anything older.)"""
    out = []
    data_dir = Path(data_dir)
    for _, f in [x for x in saved_files(data_dir, 0) if x[0] == "futures"]:
        iv = IV_MS.get(f.stem)
        try:
            df = pd.read_parquet(f)
        except Exception:
            continue                                          # unreadable files are reported by check_files
        if not len(df) or "t" not in df or "symbol" not in df:
            continue
        name = f.relative_to(data_dir)
        dup = int(df.duplicated(["t", "symbol"]).sum())
        if dup:
            _issue(out, "all", "futures", "warn", f"{name}: {_plural(dup, 'repeated row')} (same market and time)")
        nums = df.drop(columns=["t", "symbol"]).to_numpy(dtype=float)
        bad = int((~np.isfinite(nums)).any(axis=1).sum()) if nums.size else 0
        if bad:
            _issue(out, "all", "futures", "bad", f"{name}: {_plural(bad, 'row')} with a blank or impossible number")
        if iv:
            off = int((df["t"].astype("int64") % iv != 0).sum())
            if off:
                _issue(out, "all", "futures", "warn", f"{name}: {_plural(off, 'row')} not on the {f.stem} grid")
    return out


# ---------------- standalone: check your saved files ----------------

def main(repair=False):
    import coins as C
    import open_interest as oi
    t0 = time.time()
    now_ms = int(time.time() * 1000)
    issues = []
    for coin in C.ORDER:
        sym = C.COINS[coin]["symbol"].replace("/", "-")
        frames = {}
        for tf in CHECK_TFS:
            p = HERE / "data" / f"coinbase_{sym}_{tf}.parquet"
            if p.exists():
                try:
                    frames[tf] = pd.read_parquet(p)       # as saved (not re-sorted), so wrong order shows up
                except Exception:
                    pass                                   # reported by the file check below
        if not frames:
            _issue(issues, coin, "candles", "info", "no saved candles yet")
            continue
        found = check_candles(coin, frames, now_ms, gaps={tf: known_gaps(C.COINS[coin]["symbol"], tf) for tf in CHECK_TFS})
        # saved files are only refreshed while the terminal runs, so "stopped updating" just means it's closed
        found = [i for i in found if "stopped updating" not in i["text"]]
        issues += found
        try:
            issues += check_futures(coin, oi.volume_series("5m", coin), frames.get("5m"),
                                    now_ms, has_markets=True)
        except Exception as e:                                   # no futures files yet
            _issue(issues, coin, "futures", "info", f"futures data not readable yet ({type(e).__name__})")
    found, damaged = check_files(HERE / "data", now_ms)
    issues += found
    issues += check_futures_files(HERE / "data")
    rep = summarize(issues, now_ms, time.time() - t0)
    print(f"Data check ({rep['took_s']}s): {describe(rep)}\n")
    for i in rep["issues"]:
        print(f"  [{i['level'].upper():4}] {i['coin']:<4} {i['area']:<12} {i['text']}")
    if not rep["issues"]:
        print("  nothing to report")
    if damaged:
        if repair:
            print(f"\nRepairing {len(damaged)} damaged file(s):")
            repair_files(HERE / "data", damaged)
        else:
            print(f"\n{len(damaged)} damaged file(s). To set them aside so they rebuild:  python data_check.py --repair")
    print("\n(Live checks - exchange prices, order books, open trades - run inside the terminal every 30 min.)")
    return rep


if __name__ == "__main__":
    import sys
    main(repair="--repair" in sys.argv)
