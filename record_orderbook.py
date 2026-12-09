"""
record_orderbook.py - record Coinbase BTC order book snapshots, spot liquidity walls,
and draw a live heatmap of where the big orders sit.

Usage:
    Double-click this file, or run:  python record_orderbook.py
    (missing libraries install themselves on the first run)

    python record_orderbook.py --every 5 --band 2 --bucket 25

What it does, every few seconds:
  1. Grabs the order book (public data, no API key needed).
  2. Groups orders into price buckets (default $25) within +/-2% of the current price.
  3. Saves the buckets to data/orderbook/<exchange>_<symbol>/<YYYY-MM-DD_HH>.parquet (UTC hour files).
Every minute it prints the biggest walls and redraws orderbook.html (refreshes itself).
Leave the window open to keep recording. History only exists from the moment you start it.
"""

import argparse
import subprocess
from array import array
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

try:
    import ccxt
    import pandas as pd
    import pyarrow  # noqa: F401
    import plotly  # noqa: F401
except ImportError:
    print("Installing the libraries this script needs (one time only)...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "ccxt", "pandas", "pyarrow", "plotly"])
    import ccxt
    import pandas as pd

from safe_io import atomic_replace, quarantine

HERE = Path(__file__).resolve().parent


# ---------- collecting ----------

_working_limit = {}      # exchange id -> deepest request it accepted (so we don't retry refused depths every time)


def fetch_book(exchange, symbol, depth):
    """Ask for a deep book; if the exchange refuses that depth, step down and remember what worked."""
    known = _working_limit.get(exchange.id)
    if known is not None:
        return exchange.fetch_order_book(symbol, limit=known or None)
    for limit in (depth, 1000, 500, 100):
        try:
            book = exchange.fetch_order_book(symbol, limit=limit)
            _working_limit[exchange.id] = limit
            return book
        except ccxt.BadRequest:
            continue
    _working_limit[exchange.id] = 0
    return exchange.fetch_order_book(symbol)


def bucketize(book, band_pct, bucket):
    """Turn a raw book into rows of (side, bucket price, total coins) within +/- band_pct of mid."""
    bids, asks = book["bids"], book["asks"]
    if not bids or not asks:
        return None, None, []
    mid = (bids[0][0] + asks[0][0]) / 2
    lo, hi = mid * (1 - band_pct / 100), mid * (1 + band_pct / 100)
    sums = {}
    for side, levels in (("bid", bids), ("ask", asks)):
        for level in levels:
            price, size = level[0], level[1]
            if lo <= price <= hi:
                key = (side, round(price // bucket * bucket, 8))     # round: 0.05-size buckets stay exact
                sums[key] = sums.get(key, 0.0) + size
    # how far from mid the book we received actually reaches (the exchange may not send +/-2%)
    reach = min(mid - bids[-1][0], asks[-1][0] - mid) / mid * 100
    rows = [(side, p, s) for (side, p), s in sums.items()]
    return mid, reach, rows


def find_walls(rows, mid, mult, top=3):
    """A wall = a bucket holding at least `mult` times the typical (median) bucket on its side."""
    df = pd.DataFrame(rows, columns=["side", "price", "size"])
    walls = []
    for side in ("bid", "ask"):
        s = df[df["side"] == side]
        if s.empty:
            continue
        typical = s["size"].median()
        big = s[s["size"] >= mult * typical].nlargest(top, "size")
        for _, r in big.iterrows():
            walls.append(dict(side=side, price=r["price"], size=r["size"],
                              x_typical=r["size"] / typical, dist_pct=(r["price"] - mid) / mid * 100))
    return walls


# ---------- saving ----------

COLS = ["ts", "mid", "side", "price", "size"]


class CompactRows:
    """The order-book rows of the hour being recorded, kept compact in memory.

    Same rows as a list of {ts, mid, side, price, size} dicts, but packed into number columns: the time and mid
    price once per snapshot, and side / price / size per row (about 17 bytes a row instead of ~200-300 for a dict),
    so the hour being recorded across 16 exchange/coin books takes ~10x less memory. Every number keeps full
    precision (prices and sizes as 64-bit floats, exactly what the dicts held), so the heatmap, levels and saved
    files see exactly the same values."""

    __slots__ = ("snap_ts", "snap_mid", "snap_n", "side", "price", "size", "labels")

    def __init__(self):
        self.snap_ts, self.snap_mid, self.snap_n = array("q"), array("d"), array("i")   # one entry per snapshot
        self.side, self.price, self.size = array("b"), array("d"), array("d")            # one entry per row
        self.labels = []                                  # side codes -> "bid" / "ask"

    def __len__(self):
        return len(self.price)

    def _code(self, label):
        try:
            return self.labels.index(label)
        except ValueError:
            self.labels.append(label)
            return len(self.labels) - 1

    def add(self, ts_ms, mid, rows):
        """One snapshot: rows of (side, price, size)."""
        if not rows:
            return
        codes = {lab: self._code(lab) for lab in {r[0] for r in rows}}
        self.snap_ts.append(int(ts_ms))
        self.snap_mid.append(float(mid))
        self.snap_n.append(len(rows))
        self.side.extend([codes[r[0]] for r in rows])
        self.price.extend([float(r[1]) for r in rows])
        self.size.extend([float(r[2]) for r in rows])

    def frame(self):
        """The rows as a DataFrame (a copy, safe to use after the lock is released). Same columns and types as
        pd.DataFrame(list_of_dicts): ts int64, mid/price/size float64, side text."""
        if not len(self):
            return pd.DataFrame(columns=COLS)
        import numpy as np
        n = np.array(self.snap_n, dtype="int64")
        labels = np.array(self.labels, dtype=object)
        return pd.DataFrame({"ts": np.repeat(np.array(self.snap_ts, dtype="int64"), n),
                             "mid": np.repeat(np.array(self.snap_mid, dtype="float64"), n),
                             "side": labels[np.frombuffer(self.side, dtype="int8")],
                             "price": np.array(self.price, dtype="float64"),
                             "size": np.array(self.size, dtype="float64")})

    @classmethod
    def from_frame(cls, df):
        """Rows read back from the hour's saved file (resuming mid-hour after a restart). Consecutive rows with the
        same time and mid price are one snapshot, which is how they were saved."""
        out = cls()
        if df is None or not len(df):
            return out
        side = df["side"].astype(str)
        codes = {lab: out._code(lab) for lab in side.unique()}
        ts = df["ts"].astype("int64").tolist()
        mid = df["mid"].astype("float64").tolist()
        start = 0
        for k in range(1, len(ts) + 1):
            if k == len(ts) or ts[k] != ts[start] or mid[k] != mid[start]:
                out.snap_ts.append(ts[start]); out.snap_mid.append(mid[start]); out.snap_n.append(k - start)
                start = k
        out.side.extend(side.map(codes).tolist())
        out.price.extend(df["price"].astype("float64").tolist())
        out.size.extend(df["size"].astype("float64").tolist())
        return out

    def nbytes(self):
        return sum(a.itemsize * len(a) for a in (self.snap_ts, self.snap_mid, self.snap_n, self.side, self.price, self.size))


class HourlyStore:
    """Keeps the current UTC hour in memory and rewrites that hour's file each flush."""

    def __init__(self, folder: Path):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.hour, self.rows = None, CompactRows()

    def path_for(self, hour):
        return self.folder / f"{hour}.parquet"

    @staticmethod
    def hour_of(ts_ms):
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d_%H")

    def needs_roll(self, ts_ms):
        return self.hour_of(ts_ms) != self.hour

    def roll_load(self, ts_ms):
        """The disk part of starting a new hour: save the finished hour, read the new hour's file if it exists
        (resume mid-hour). Returns (hour, rows) for install(). The terminal does this outside its lock."""
        hour = self.hour_of(ts_ms)
        if self.hour is not None:
            self.flush()
        p = self.path_for(hour)
        rows = CompactRows()
        if p.exists():
            try:
                rows = CompactRows.from_frame(pd.read_parquet(p))
            except Exception:                             # cut short by a crash: keep it aside, record this hour afresh
                quarantine(p, self.folder.parent.parent)  # (otherwise every snapshot this hour would fail)
        return hour, rows

    def install(self, hour, rows):
        self.hour, self.rows = hour, rows if isinstance(rows, CompactRows) else CompactRows.from_frame(pd.DataFrame(rows, columns=COLS))

    def add(self, ts_ms, mid, rows):
        if self.needs_roll(ts_ms):
            self.install(*self.roll_load(ts_ms))
        self.rows.add(ts_ms, mid, rows)

    def flush(self):
        if not self.rows:
            return
        df = self.rows.frame().astype({"ts": "int64", "mid": "float64", "side": "category",
                                             "price": "float64", "size": "float32"})
        tmp = self.path_for(self.hour).with_suffix(".tmp")
        df.to_parquet(tmp, index=False)
        atomic_replace(tmp, self.path_for(self.hour))  # swap in whole so a crash can't corrupt it (retries while the
                                                       # backup or antivirus has the file open for a moment)

    def recent(self, hours):
        files = sorted(self.folder.glob("*.parquet"))[-(hours + 1):]
        frames = [pd.read_parquet(f) for f in files if self.hour is None or f.stem != self.hour]
        if len(self.rows):
            frames.append(self.rows.frame())
        if not frames:
            return pd.DataFrame(columns=["ts", "mid", "side", "price", "size"])
        df = pd.concat(frames, ignore_index=True)
        cutoff = df["ts"].max() - hours * 3600 * 1000
        return df[df["ts"] >= cutoff]


# ---------- charting ----------

def draw(history, latest_rows, mid, walls, symbol, refresh_seconds, out=HERE / "orderbook.html",
         bin_seconds=30):
    import numpy as np
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    h = history.copy()
    h["t"] = pd.to_datetime(h["ts"] // (bin_seconds * 1000) * (bin_seconds * 1000), unit="ms", utc=True)
    h["t"] = h["t"].dt.tz_convert("America/Chicago")
    # average size in each 30s slice; buckets with no orders count as 0
    snaps_per_bin = h.groupby("t")["ts"].nunique()
    heat = h.groupby(["price", "t"])["size"].sum().unstack(fill_value=0) / snaps_per_bin
    mids = h.groupby("t")["mid"].mean()

    fig = make_subplots(rows=1, cols=2, shared_yaxes=True, column_widths=[0.8, 0.2], horizontal_spacing=0.01,
                        subplot_titles=("Liquidity heatmap (brighter = more BTC resting)", "Book right now"))
    fig.add_trace(go.Heatmap(x=heat.columns, y=heat.index, z=np.log1p(heat.values), customdata=heat.values,
                             colorscale="Inferno", showscale=False,
                             hovertemplate="%{x|%I:%M %p}<br>$%{y:,.0f}<br>%{customdata:.2f} BTC<extra></extra>"),
                  row=1, col=1)
    fig.add_trace(go.Scatter(x=mids.index, y=mids.values, mode="lines", line=dict(color="#00e5ff", width=2),
                             name="price", hovertemplate="$%{y:,.2f}<extra></extra>"), row=1, col=1)

    now = pd.DataFrame(latest_rows, columns=["side", "price", "size"])
    wall_prices = {(w["side"], w["price"]) for w in walls}
    for side, color, wall_color in (("bid", "#2e7d32", "#69f0ae"), ("ask", "#c62828", "#ff8a80")):
        s = now[now["side"] == side]
        colors = [wall_color if (side, p) in wall_prices else color for p in s["price"]]
        fig.add_trace(go.Bar(x=s["size"], y=s["price"], orientation="h", marker_color=colors, name=side,
                             hovertemplate="$%{y:,.0f}: %{x:.2f} BTC<extra></extra>"), row=1, col=2)

    updated = pd.Timestamp.now(tz="America/Chicago").strftime("%I:%M:%S %p")
    fig.update_layout(title=f"{symbol} order book  ·  ${mid:,.2f}  ·  updated {updated} CT  "
                            f"·  bright bars on the right = walls",
                      template="plotly_dark", height=820, showlegend=False, bargap=0.05)
    fig.update_xaxes(title_text="BTC", row=1, col=2)
    html = fig.to_html(include_plotlyjs="cdn")
    if refresh_seconds:
        html = html.replace("<head>", f'<head><meta http-equiv="refresh" content="{refresh_seconds}">', 1)
    Path(out).write_text(html, encoding="utf-8")


# ---------- main loop ----------

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--exchange", default="coinbase")
    p.add_argument("--symbol", default="BTC/USD")
    p.add_argument("--every", type=float, default=5, help="seconds between snapshots")
    p.add_argument("--band", type=float, default=2.0, help="record +/- this %% around price")
    p.add_argument("--bucket", type=float, default=25, help="price bucket size in $")
    p.add_argument("--depth", type=int, default=5000, help="levels to request per side")
    p.add_argument("--wall", type=float, default=3.0, help="wall = this many times the typical bucket")
    p.add_argument("--hours", type=int, default=2, help="hours of history shown on the heatmap")
    args = p.parse_args()

    exchange = getattr(ccxt, args.exchange)({"enableRateLimit": True})
    try:
        exchange.load_markets()
    except ccxt.NetworkError as e:
        raise SystemExit(f"Couldn't reach {args.exchange} ({type(e).__name__}) - check your internet connection.")

    safe = args.symbol.replace("/", "-").replace(":", "_")
    store = HourlyStore(HERE / "data" / "orderbook" / f"{exchange.id}_{safe}")
    print(f"Recording {args.exchange} {args.symbol}: snapshot every {args.every:g}s, "
          f"+/-{args.band:g}% in ${args.bucket:g} buckets")
    print(f"Saving to {store.folder}")
    print("Leave this window open. Close it (or press Ctrl+C) to stop.\n")

    last_report, snaps, warned = 0.0, 0, False
    try:
        while True:
            started = time.time()
            try:
                book = fetch_book(exchange, args.symbol, args.depth)
                mid, reach, rows = bucketize(book, args.band, args.bucket)
                if rows:
                    store.add(exchange.milliseconds(), mid, rows)
                    snaps += 1
                    if reach < args.band and not warned:
                        print(f"Note: {args.exchange} only sent orders within +/-{reach:.2f}% of price, "
                              f"so that's what gets recorded.\n")
                        warned = True
            except (ccxt.NetworkError, ccxt.ExchangeError) as e:
                print(f"{time.strftime('%I:%M:%S %p')}  hiccup ({type(e).__name__}), retrying")

            if time.time() - last_report >= 60 and snaps:
                last_report = time.time()
                store.flush()
                walls = find_walls(rows, mid, args.wall)
                print(f"{time.strftime('%I:%M:%S %p')}  BTC ${mid:,.2f}  ·  {snaps} snapshots this session")
                for w in sorted(walls, key=lambda w: -w["price"]):
                    tag = "ASK wall (sellers)" if w["side"] == "ask" else "BID wall (buyers) "
                    print(f"    {tag}  ${w['price']:>10,.0f}  {w['size']:7.2f} BTC  "
                          f"{w['x_typical']:4.1f}x typical  {w['dist_pct']:+.2f}%")
                if not walls:
                    print("    no walls right now")
                try:
                    draw(store.recent(args.hours), rows, mid, walls, args.symbol, refresh_seconds=60)
                except Exception as e:      # a chart problem should never stop the recording
                    print(f"    (chart skipped: {e})")

            time.sleep(max(0.0, args.every - (time.time() - started)))
    finally:
        store.flush()
        print("Saved.")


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
