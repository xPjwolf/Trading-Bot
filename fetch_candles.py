"""
fetch_candles.py - pull BTC candle history through CCXT, save it, and chart it.

Usage:
    Double-click this file, or run:  python fetch_candles.py
    (missing libraries install themselves on the first run)
    python fetch_candles.py                       # 1m to 1w candles (1m: 7 days, 15m-4h: 1 year, 1d/1w: 5 years)
    python fetch_candles.py --exchange coinbase --symbol BTC/USD    # if Binance is blocked where you are

Run it again any time: it only downloads candles newer than what's already saved.
Output goes to ./data/<exchange>_<symbol>_<timeframe>.parquet plus a chart.html.
No API key needed - candles are public market data.
"""

import argparse
import json
import threading
import time
import sys
import traceback
from pathlib import Path

# The needed libraries must already be installed (nothing is installed automatically at import time).
try:
    import ccxt
    import pandas as pd
    import pyarrow  # noqa: F401
    import plotly  # noqa: F401
except ImportError as e:
    raise ImportError("A library this script needs is not installed ({}). Install the pinned versions with: "
                      "python -m pip install -r requirements.txt -c constraints.txt".format(e.name or e)) from None

import weakref

import numpy as np
from safe_io import atomic_replace, quarantine

HERE = Path(__file__).resolve().parent      # save next to this script, wherever it's run from
DATA_DIR = HERE / "data"
TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]
# How much history to keep per timeframe (small candles = lots of rows, so less history).
HISTORY_DAYS = {"1m": 7, "5m": 60, "15m": 365, "30m": 365, "1h": 365, "4h": 365, "1d": 1825, "1w": 1825}
# If the exchange doesn't offer a timeframe, build it from a smaller one.
BUILD_FROM = {"4h": "1h", "1w": "1d", "30m": "15m", "1d": "1h"}
WEEK_MS = 7 * 86_400_000
MONDAY_OFFSET = 4 * 86_400_000          # epoch was a Thursday; weekly candles start Monday 00:00 UTC
COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]
NO_OLDER = set()          # (exchange, symbol, timeframe) with no history before what we have
RECHECK = 3               # every refresh re-downloads the newest 3 saved candles: an exchange can still revise a
                          # candle for a little while after it closes (late trades), and a PC clock running ahead
                          # can save one a moment too early - the newer copy replaces the saved one
FILL_MIN_MS = 10 * 60_000 # a hole of 10+ minutes inside saved history gets asked for again: 10 candles at 1m (shorter
                          # ones are usually minutes with no trades), 2 at 5m, any missing 15m+ candle
FILL_PER_RUN = 2          # at most 2 holes per file per refresh...
ASKED_GAPS = {}           # ...and each hole at most once an hour while it's still unconfirmed: (file, start) -> when asked
RE_ASK_MS = 3_600_000
# Holes the exchange itself has no candles for (an outage at Coinbase, or nobody traded): once an answer comes back
# empty at least an hour after the hole ended, it's written here and never asked for again. The data check reads this
# file and lists those holes as an exchange outage instead of a problem. {"coinbase BTC/USD 5m": [[first, last, checked]]}
GAPS_NAME = "candle_gaps.json"           # in DATA_DIR
GAPS_LOCK = threading.Lock()

# ---- one shared request pace per exchange ----
# Several threads talk to the same exchange (Coinbase: one candle thread per coin + its order-book thread).
# CCXT paces each connection on its own (and allows Coinbase ~29 requests/s), but Coinbase only allows
# ~10/s per computer for public data - so every connection to an exchange shares one pacer instead.
SAFE_RATE = {"coinbase": 6.0, "coinbaseexchange": 5.0}     # requests per second, well under the exchange's limit
PACERS = {}
_PACER_LOCK = threading.Lock()


class Pacer:
    def __init__(self, name, per_second):
        self.name, self.gap = name, 1.0 / per_second
        self.lock, self.next_t, self.cool_until, self.warned = threading.Lock(), 0.0, 0.0, 0.0

    def wait(self, cost=None):
        with self.lock:
            now = time.time()
            t = max(now, self.next_t, self.cool_until)
            self.next_t = t + self.gap
        if t > now:
            time.sleep(t - now)

    def cool(self, seconds, why=""):
        """The exchange said 'too fast': every thread using it pauses together, then carries on."""
        with self.lock:
            self.cool_until = max(self.cool_until, time.time() + seconds)
            say = time.time() - self.warned > 60
            if say:
                self.warned = time.time()
        if say:
            print(f"{time.strftime('%I:%M:%S %p')}  {self.name} asked us to slow down{why} - pausing {seconds:.0f}s, "
                  f"then continuing (no data lost)")


def pace(exchange):
    """Make this connection share its exchange's pacer. Safe to call more than once."""
    with _PACER_LOCK:
        p = PACERS.get(exchange.id)
        if p is None:
            own = max(1, getattr(exchange, "rateLimit", 100) or 100) / 1000
            rate = min(SAFE_RATE.get(exchange.id, 1 / own), 1 / own)
            p = PACERS[exchange.id] = Pacer(getattr(exchange, "name", exchange.id), rate)
    exchange.rateLimit = max(exchange.rateLimit or 0, p.gap * 1000)
    exchange.throttle = p.wait
    exchange.pacer = p
    return exchange


def cool_down(exchange, seconds, why=""):
    p = getattr(exchange, "pacer", None)
    if p:
        p.cool(seconds, why)
    else:
        time.sleep(seconds)


def ohlcv(exchange, symbol, timeframe, since=None, limit=None, tries=8):
    """fetch_ohlcv that waits and retries (same page) when the exchange is busy or rate-limits us,
    so a long first download keeps its progress instead of starting over."""
    for i in range(tries):
        try:
            return exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=limit)
        except ccxt.NetworkError as e:          # includes RateLimitExceeded / timeouts / exchange busy
            if i == tries - 1:
                raise
            cool_down(exchange, min(30, 3 * (i + 1)), f" ({symbol} {timeframe} candles)" if isinstance(e, ccxt.RateLimitExceeded) else "")


def make_exchange(name: str) -> ccxt.Exchange:
    exchange = pace(getattr(ccxt, name)({"enableRateLimit": True}))  # shared pace per exchange
    exchange.load_markets()
    return exchange


def file_for(exchange_id: str, symbol: str, timeframe: str) -> Path:
    safe = symbol.replace("/", "-").replace(":", "_")
    return DATA_DIR / f"{exchange_id}_{safe}_{timeframe}.parquet"


def save_parquet(df, path, tries=5):
    """Write a candle file safely: write a temporary copy, then swap it in whole. Anything reading the file at
    the same moment (the backup, data_check.py, a crash or power cut mid-save) sees the old file or the new one,
    never half of one. On Windows the swap is refused while another program has the file open for a moment,
    so it waits and tries again."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    df.to_parquet(tmp, index=False)
    atomic_replace(tmp, path, tries=tries)


_SAVED = {}               # path -> (file size, change time, candles): the copy last read or written, so the
                          # once-a-minute refresh doesn't re-read every file from disk when it hasn't changed


def _stamp(path):
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def read_saved(path):
    """A saved candle file, or None if there is none. A file a crash or power cut left unreadable is moved to
    data/damaged/ (then downloaded again) instead of stopping this coin's candles every minute.
    If the file hasn't changed since this program last read or wrote it, the copy in memory is used."""
    path = Path(path)
    if not path.exists():
        _SAVED.pop(str(path), None)
        return None
    hit = _SAVED.get(str(path))
    try:
        if hit and hit[0] == _stamp(path):
            return hit[1].copy()
    except OSError:
        pass
    try:
        df = pd.read_parquet(path)
    except Exception:
        _SAVED.pop(str(path), None)
        quarantine(path, DATA_DIR)
        return None
    try:
        _SAVED[str(path)] = (_stamp(path), df.copy())
    except OSError:
        pass
    return df


def save_if_changed(df, path, old):
    """Save candles unless they're exactly what the file already holds (most minutes, for 1h/4h/daily/weekly)."""
    path = Path(path)
    if old is not None and path.exists() and len(df) == len(old) and list(df.columns) == list(old.columns) \
            and df.reset_index(drop=True).equals(old.reset_index(drop=True)):
        return False
    save_parquet(df, path)
    try:
        _SAVED[str(path)] = (_stamp(path), df.copy())
    except OSError:
        pass
    return True


def clean(df, tf_ms):
    """Candles as we want them saved: whole-number millisecond times on the timeframe's grid, real prices,
    one row per time, oldest first."""
    if not len(df):
        return df
    df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
    df = df[(df[["open", "high", "low", "close"]] > 0).all(axis=1)]
    df = df.astype({"timestamp": "int64", "open": "float64", "high": "float64", "low": "float64",
                    "close": "float64", "volume": "float64"})
    if tf_ms < 86_400_000:                        # intraday candles must sit on their grid (daily/weekly candles can
        df = df[df["timestamp"] % tf_ms == 0]     # start at a different hour on some exchanges - left as sent)
    return df.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)


def fill_min(tf_ms):
    return max(1, -(-FILL_MIN_MS // tf_ms))


def holes(ts, tf_ms, min_len=None):
    """Gaps of at least min_len missing candles inside sorted timestamps: [(first_missing, last_missing)]."""
    if len(ts) < 2:
        return []
    min_len = fill_min(tf_ms) if min_len is None else min_len
    out = []
    for a, b in zip(ts[:-1], ts[1:]):
        if (b - a) // tf_ms - 1 >= min_len:
            out.append((int(a) + tf_ms, int(b) - tf_ms))
    return out


def gaps_key(exchange_id, symbol, timeframe):
    return f"{exchange_id} {symbol} {timeframe}"


def load_gaps(path=None):
    """{key: [[first_missing, last_missing, checked_ms], ...]} - holes the exchange confirmed it has nothing for."""
    path = Path(path or DATA_DIR / GAPS_NAME)
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except Exception:                             # unreadable (cut short by a crash): set aside, start again
        quarantine(path, path.parent)
        return {}


def confirm_gap(key, a, b, now_ms, tf_ms, keep_ms):
    """Remember that the exchange answered "nothing" for [a, b]. Final only if asked 1h+ after the hole ended."""
    with GAPS_LOCK:
        gaps = load_gaps()
        rows = [r for r in gaps.get(key, []) if r[1] >= now_ms - keep_ms and not (r[0] == a and r[1] == b)]
        rows.append([int(a), int(b), int(now_ms)])
        gaps[key] = sorted(rows)
        DATA_DIR.mkdir(exist_ok=True)
        path = DATA_DIR / GAPS_NAME
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(gaps, indent=1))
        atomic_replace(tmp, path)


def gap_final(row, tf_ms):
    return row[2] >= row[1] + tf_ms + RE_ASK_MS


def fetch_history(exchange, symbol, timeframe, since_ms, quiet=False, stop_ms=None):
    """Page forward from since_ms until we reach the present (or stop_ms)."""
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    rows, cursor = [], since_ms
    while True:
        batch = ohlcv(exchange, symbol, timeframe, since=cursor, limit=1000)
        end = stop_ms or exchange.milliseconds()
        if not batch:
            # nothing in this window (before the coin was listed, or a quiet stretch / exchange outage):
            # step past it instead of giving up, so the recent candles still get downloaded
            cursor += 300 * tf_ms                 # Coinbase's page size - never skips past real candles
            if cursor + tf_ms >= end:
                break
            continue
        rows += batch
        last = batch[-1][0]
        if not quiet:
            print(f"  {timeframe}: {len(rows):>6} candles, up to {pd.to_datetime(last, unit='ms')}", end="\r")
        if last + tf_ms >= end:
            break
        cursor = max(cursor + tf_ms, last + tf_ms)
    if not quiet:
        print()
    return rows


def update(exchange, symbol, timeframe, days, quiet=False):
    path = file_for(exchange.id, symbol, timeframe)
    old = read_saved(path)
    if old is None:
        old = pd.DataFrame(columns=COLUMNS)

    days = days or HISTORY_DAYS.get(timeframe, 365)
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    target_start = exchange.milliseconds() - days * 24 * 60 * 60 * 1000
    parts = [old]
    if len(old):
        key = (exchange.id, symbol, timeframe)
        if int(old["timestamp"].min()) > target_start + tf_ms and key not in NO_OLDER:   # history shorter than wanted
            older = fetch_history(exchange, symbol, timeframe, target_start, quiet,
                                  stop_ms=int(old["timestamp"].min()))
            parts.append(pd.DataFrame(older, columns=COLUMNS))
            if not any(r[0] < int(old["timestamp"].min()) for r in older):
                NO_OLDER.add(key)          # the exchange has nothing older (coin listed later) - stop asking this run
        # fill holes left inside the saved history (an exchange hiccup that answered "nothing here" once)
        ts = old["timestamp"].astype("int64").sort_values().to_numpy()
        now = exchange.milliseconds()
        gkey = gaps_key(exchange.id, symbol, timeframe)
        final = {(r[0], r[1]) for r in load_gaps().get(gkey, []) if gap_final(r, tf_ms)}
        todo = [h for h in holes(ts[ts >= target_start], tf_ms) if h not in final
                and now - ASKED_GAPS.get((key, h[0]), -RE_ASK_MS) >= RE_ASK_MS][-FILL_PER_RUN:]
        for a, b in todo:
            ASKED_GAPS[(key, a)] = now
            got = [r for r in fetch_history(exchange, symbol, timeframe, a, True, stop_ms=b + tf_ms) if a <= r[0] <= b]
            parts.append(pd.DataFrame(got, columns=COLUMNS))
            if not got:                       # the exchange has nothing there either (an outage on its side)
                confirm_gap(gkey, a, b, now, tf_ms, days * 86_400_000)
        # resume where we left off, re-checking the newest few saved candles (see RECHECK)
        since = int(old["timestamp"].max()) - (RECHECK - 1) * tf_ms
    else:
        since = target_start

    parts.append(pd.DataFrame(fetch_history(exchange, symbol, timeframe, since, quiet), columns=COLUMNS))
    got = [p for p in parts if len(p)]
    if not got:                                   # the exchange sent nothing (yet) - an empty file, not a crash
        df = pd.DataFrame({c: pd.Series(dtype="int64" if c == "timestamp" else "float64") for c in COLUMNS})
    else:
        # newer downloads win over what was saved (a candle the exchange revised replaces the old copy)
        df = clean(pd.concat(got), tf_ms)

    # Drop the candle that is still forming - using it would leak future info into backtests.
    df = df[df["timestamp"] + tf_ms <= exchange.milliseconds()].reset_index(drop=True)

    DATA_DIR.mkdir(exist_ok=True)
    save_if_changed(df, path, old if len(old) else None)
    if not quiet:
        print(f"  saved {len(df)} closed candles -> {path}")
    return df


_CHECKED = {}             # id(candles) -> (weak link, answer): the saved history is checked once, not every 2 seconds


def _sorted_clean(df):
    """True when candle times only go up (no repeats) and no price/volume is missing - the normal case."""
    if df is None or not len(df):
        return False
    hit = _CHECKED.get(id(df))
    if hit is not None and hit[0]() is df and hit[1] == len(df):
        return hit[2]
    ts = df["timestamp"].to_numpy()
    ok = not (len(ts) > 1 and not (np.diff(ts) > 0).all())
    for c in ("open", "high", "low", "close", "volume"):
        if not ok:
            break
        v = df[c].to_numpy()
        ok = not pd.isna(v).any()
    if len(df) > 50:
        if len(_CHECKED) > 200:
            for k in [k for k, h in _CHECKED.items() if h[0]() is None]:
                del _CHECKED[k]
        _CHECKED[id(df)] = (weakref.ref(df), len(df), ok)
    return ok


def resample(base: pd.DataFrame, tf_ms: int) -> pd.DataFrame:
    """Combine small candles into bigger ones (4h buckets start at 00:00, 04:00, ... UTC;
    weekly candles start Monday 00:00 UTC)."""
    off = MONDAY_OFFSET if tf_ms == WEEK_MS else 0
    if _sorted_clean(base):                       # fast path (same result as below): candles already in time order
        ts = base["timestamp"].to_numpy().astype("int64")
        bucket = (ts - off) // tf_ms * tf_ms + off
        start = np.flatnonzero(np.r_[True, bucket[1:] != bucket[:-1]])
        end = np.r_[start[1:], len(ts)] - 1
        col = lambda c: base[c].to_numpy()
        out = pd.DataFrame({"timestamp": bucket[start], "open": col("open")[start],
                            "high": np.maximum.reduceat(col("high"), start), "low": np.minimum.reduceat(col("low"), start),
                            "close": col("close")[end], "volume": np.add.reduceat(col("volume"), start)})
        return out[COLUMNS]
    df = base.copy()
    df["bucket"] = (df["timestamp"] - off) // tf_ms * tf_ms + off
    out = df.groupby("bucket").agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                   close=("close", "last"), volume=("volume", "sum")).reset_index()
    return out.rename(columns={"bucket": "timestamp"})[COLUMNS]


def build_from(base: pd.DataFrame, exchange, symbol, timeframe, base_tf, quiet=False):
    """Make bigger candles (e.g. 4h) from smaller ones (e.g. 1h) when the exchange doesn't offer them."""
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    out = resample(base, tf_ms)
    out = out[out["timestamp"] + tf_ms <= exchange.milliseconds()]   # only finished candles
    if len(out) and base["timestamp"].min() > out["timestamp"].iloc[0]:
        out = out.iloc[1:]                                            # first bucket may be partial
    out = out.reset_index(drop=True)
    path = file_for(exchange.id, symbol, timeframe)
    save_if_changed(out, path, read_saved(path))
    if not quiet:
        print(f"  {exchange.id} has no {timeframe} candles - built {len(out)} from {base_tf} -> {path}")
    return out


def with_live_candle(exchange, symbol, frames):
    """For the chart only: add the candle that's still forming, so you see the current price.
    One request (the latest 1-minute candles); every bigger timeframe's forming candle is built from 1-minute
    candles, so refreshing the chart costs 1 request instead of 6. (Saved files never include it.)"""
    live = pd.DataFrame(ohlcv(exchange, symbol, "1m", limit=3, tries=2), columns=COLUMNS)
    base = frames.get("1m")
    if base is not None and _sorted_clean(base) and len(live) and _sorted_clean(live) \
            and int(live["timestamp"].iloc[0]) > int(base["timestamp"].iloc[0]):
        return _with_live_fast(exchange, frames, base, live)
    m1 = pd.concat([d for d in (base, live) if d is not None and len(d)]) if (len(live) or (base is not None and len(base))) \
        else pd.DataFrame(columns=COLUMNS)
    if len(m1):
        m1 = m1.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    shown = {}
    for tf, df in frames.items():
        if tf == "1m":
            shown[tf] = m1
            continue
        tf_ms = exchange.parse_timeframe(tf) * 1000
        start = int(df["timestamp"].max()) + tf_ms if df is not None and len(df) else 0
        recent = m1[m1["timestamp"] >= start] if len(m1) else m1
        if not len(recent):
            shown[tf] = df
            continue
        forming = resample(recent, tf_ms)
        parts = [d for d in (df, forming) if d is not None and len(d)]
        shown[tf] = pd.concat(parts).drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    return shown

def _join(old, new):
    """old (in time order) + newer candles: same as concat + keep the newer copy of a repeated time + sort,
    without re-sorting the whole history every 2 seconds."""
    if new is None or not len(new):
        return old
    if old is None or not len(old):
        return new.reset_index(drop=True)
    cut = int(np.searchsorted(old["timestamp"].to_numpy(), int(new["timestamp"].iloc[0]), side="left"))
    tail = old.iloc[cut:]
    if len(tail) and not tail["timestamp"].isin(new["timestamp"]).all():   # rare: an older candle between the new ones
        return pd.concat([old, new]).drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    return pd.concat([old.iloc[:cut], new], ignore_index=True)


def _with_live_fast(exchange, frames, base, live):
    """with_live_candle for the normal case (saved candles in time order): only the newest rows are touched."""
    m1 = _join(base, live)
    shown = {}
    for tf, df in frames.items():
        if tf == "1m":
            shown[tf] = m1
            continue
        tf_ms = exchange.parse_timeframe(tf) * 1000
        if df is not None and len(df) and not _sorted_clean(df):
            start = int(df["timestamp"].max()) + tf_ms      # unusual file: the original (slower) way
            recent = m1[m1["timestamp"] >= start]
            if not len(recent):
                shown[tf] = df
                continue
            shown[tf] = pd.concat([df, resample(recent, tf_ms)]).drop_duplicates("timestamp", keep="last") \
                .sort_values("timestamp").reset_index(drop=True)
            continue
        start = int(df["timestamp"].iloc[-1]) + tf_ms if df is not None and len(df) else 0
        k = int(np.searchsorted(m1["timestamp"].to_numpy(), start, side="left"))
        recent = m1.iloc[k:]
        if not len(recent):
            shown[tf] = df
            continue
        shown[tf] = _join(df, resample(recent, tf_ms))
    return shown


def chart(frames, symbol, refresh_seconds=None, out=HERE / "chart.html"):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.03)
    tfs = list(frames)
    for i, tf in enumerate(tfs):
        df = frames[tf].tail(300).copy()
        df["time"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        first = i == 0
        fig.add_trace(go.Candlestick(x=df["time"], open=df["open"], high=df["high"], low=df["low"],
                                     close=df["close"], name=tf, visible=first), row=1, col=1)
        fig.add_trace(go.Bar(x=df["time"], y=df["volume"], name=f"{tf} volume", visible=first,
                             marker_color="#5b8def"), row=2, col=1)

    last = frames[tfs[0]].iloc[-1]
    updated = pd.Timestamp.now(tz="America/Chicago").strftime("%I:%M:%S %p")
    buttons = [dict(label=tf, method="update",
                    args=[{"visible": [t == tf for t in tfs for _ in (0, 1)]}])
               for tf in tfs]
    fig.update_layout(
        title=f"{symbol}  ${last['close']:,.2f}   ·   updated {updated} CT",
        template="plotly_dark", xaxis_rangeslider_visible=False, showlegend=False, height=780,
        updatemenus=[dict(type="buttons", direction="right", x=0, y=1.08, buttons=buttons)],
        uirevision="keep",
    )

    # Remember which timeframe button you picked across the auto-refreshes.
    remember = """
    var gd = document.getElementById('{plot_id}');
    var n = %d, KEY = 'chart_tf';
    function show(i) {
      var vis = []; for (var t = 0; t < n; t++) { vis.push(t === i, t === i); }
      Plotly.update(gd, {visible: vis}, {'updatemenus[0].active': i});
    }
    try { var saved = parseInt(localStorage.getItem(KEY)); if (saved > 0 && saved < n) show(saved); } catch (e) {}
    gd.on('plotly_buttonclicked', function (ev) {
      try { localStorage.setItem(KEY, ev.active); } catch (e) {}
    });
    """ % len(tfs)

    html = fig.to_html(include_plotlyjs="cdn", post_script=remember)
    if refresh_seconds:
        html = html.replace("<head>", f'<head><meta http-equiv="refresh" content="{refresh_seconds}">', 1)
    Path(out).write_text(html, encoding="utf-8")
    return out


def refresh_all(exchange, symbol, days, quiet=False):
    frames = {}
    for tf in TIMEFRAMES:
        if not quiet:
            print(f"{exchange.id} {symbol} {tf}")
        if tf in exchange.timeframes:
            frames[tf] = update(exchange, symbol, tf, days, quiet=quiet)
        else:
            base = BUILD_FROM[tf]
            frames[tf] = build_from(frames[base], exchange, symbol, tf, base, quiet=quiet)
    return frames


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--exchange", default="binanceusdm", help="ccxt id: binanceusdm, bybit, coinbase, ...")
    p.add_argument("--symbol", default="BTC/USDT:USDT", help="perp on Binance/Bybit; BTC/USD on Coinbase")
    p.add_argument("--days", type=int, default=None, help="override history length (default: per timeframe)")
    p.add_argument("--every", type=int, default=60, help="seconds between updates")
    p.add_argument("--once", action="store_true", help="update once and exit instead of running live")
    args = p.parse_args()

    try:
        exchange = make_exchange(args.exchange)
    except ccxt.NetworkError as e:   # includes geo-blocks (HTTP 451) and connection failures
        print(f"Couldn't reach {args.exchange} ({type(e).__name__}).")
        if args.exchange == "coinbase":
            raise SystemExit("Coinbase didn't answer either - check your internet connection.")
        print("Binance/Bybit block some countries, including the US. Switching to Coinbase BTC/USD...")
        args.exchange, args.symbol = "coinbase", "BTC/USD"
        try:
            exchange = make_exchange(args.exchange)
        except ccxt.NetworkError:
            raise SystemExit("Coinbase didn't answer either - check your internet connection.")

    frames = refresh_all(exchange, args.symbol, args.days)
    chart(with_live_candle(exchange, args.symbol, frames), args.symbol,
          refresh_seconds=None if args.once else args.every)
    if args.once:
        print("\nDone! Open chart.html (in the same folder as this script) to see the chart.")
        return

    print(f"\nLIVE: updating every {args.every} seconds. Open chart.html - it refreshes itself.")
    print("Leave this window open. Close it (or press Ctrl+C) to stop.\n")
    while True:
        time.sleep(args.every)
        try:
            frames = refresh_all(exchange, args.symbol, args.days, quiet=True)
            shown = with_live_candle(exchange, args.symbol, frames)
            chart(shown, args.symbol, refresh_seconds=args.every)
            price = shown[TIMEFRAMES[0]]["close"].iloc[-1]
            print(f"{time.strftime('%I:%M:%S %p')}  BTC ${price:,.2f}  "
                  f"({len(frames[TIMEFRAMES[0]])} closed {TIMEFRAMES[0]} candles saved)")
        except (ccxt.NetworkError, ccxt.ExchangeError) as e:
            print(f"{time.strftime('%I:%M:%S %p')}  hiccup ({type(e).__name__}), trying again next minute")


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
