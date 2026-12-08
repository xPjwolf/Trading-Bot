"""
strategy.py - the trading rules, shared by the backtester (backtest.py) and live paper trading (terminal.py).

Two setups, both evaluated when a 5-minute candle closes:

A) WALL-BACKED FVG  (trend continuation)
   1. Context: trade with the higher-timeframe trend.
      Long  = last closed 4h close is above the middle of the last 24h range AND the last two 1h swing lows are rising.
      Short = the mirror image.
   2. Zone: an unfilled 15-minute fair value gap (FVG) with a 25+ BTC wall within $50 of it.
   3. Trigger: a 5m candle dips into the gap and closes back out of it in the trade direction,
      the wall is still there, and buy/sell delta agrees (positive for longs, negative for shorts).
   4. Filters: London/New York hours only (07:00-21:00 UTC); skip longs if funding > +0.05%/8h, shorts if < -0.05%.
   5. Stop: just beyond the wall (or the far side of the gap, whichever is further), and never closer than one
      average 5m candle range (ATR 14) so normal noise doesn't stop the trade out.
   6. Target: the nearest high/low left by an earlier (completed) session or the previous day, or 2x the risk
      (after costs), whichever comes first.

B) SWEEP & REVERSAL OFF A WALL  (shown for shorts; longs are the mirror)
   1. Sweep: a 5m candle wicks above a liquidity level (session high, previous day's high, 15m/1h swing high)
      and closes back below it.
   2. Wall respected: a 25+ BTC ask wall sits at/just above the sweep (within $50) and the wick did not trade through it.
   3. Exhaustion: less liquidity resting above the wall than below price (within 0.5%).
   4. Target: the biggest bid cluster (15+ BTC) within 1.5% below - or the nearest session low.
   5. Required confirmations: RSI(14) on 5m >= 70 (on the sweep candle or the one before) AND negative delta.
   6. Stop: just above the wall / sweep wick.
   7. Filter: London/New York hours only.

Both: risk 1% of the account per trade INCLUDING fees + slippage, need at least 1.5x reward-to-risk AFTER those
costs, max 2 open trades, max 12h in a trade.
Every number lives in CONFIG below so it can be tuned in one place.
"""

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

CONFIG = dict(
    wall_btc=25.0,            # a "wall" = this much BTC resting at one $25 price level (all exchanges combined)
    wall_near=50.0,           # wall must be within this many $ of the gap / sweep level
    target_cluster_btc=15.0,  # setup B target: bid/ask cluster at least this big
    target_search=0.015,      # ...within 1.5% of price
    exhaust_band=0.005,       # setup B exhaustion: compare liquidity within 0.5% beyond the wall vs. 0.5% behind price
    rsi_overbought=70.0, rsi_oversold=30.0,
    funding_limit=0.05,       # % per 8h: skip setup A longs above +0.05, shorts below -0.05
    trade_hours_utc=(7, 21),  # London open -> New York close
    min_rr=1.5, default_rr=2.0,
    stop_buffer=10.0,         # $ beyond the wall / wick
    min_stop_atr=1.0,         # stop at least this many x the average 5m candle range (ATR 14) from entry, so
                              # normal noise doesn't hit it; size shrinks to keep risk at 1%. 0 = pure wall stops
    target_buffer=10.0,       # $ in front of the target cluster
    fvg_max_age_h=24,
    swing_lookback=2,         # bars on each side to confirm a swing high/low
    sweep_fresh_bars=12,      # level must not have been closed above (shorts) in the last hour of 5m candles
    risk_pct=1.0,             # % of the account risked per trade
    max_open=2,
    max_hold_h=12,
    cooldown_min=30,          # after a trade closes, the same setup+direction waits this long before re-entering
    max_leverage=10.0,        # Coinbase US perpetual-style futures allow up to 10x intraday
    fee_pct=0.04,             # % of notional per side. Coinbase US BTC perps: ~0.02% trading fee + $0.15/contract
                              # (0.01 BTC) exchange/clearing charge = ~0.04%. Change this if your fee tier differs.
    slippage_pct=0.02,        # % of price per fill
    bucket=25.0,              # order book price bucket size ($), same as the terminal
)

SESSIONS = [("Asia", 0, 8), ("London", 7, 16), ("New York", 13, 21)]
H, D = 3_600_000, 86_400_000


def _chk(name, ok, detail):
    """One line of the live checklist: ok is True / False / None (can't be judged until an earlier step passes)."""
    return dict(name=name, ok=None if ok is None else bool(ok), detail=detail)


def _rsi_max(a, b):
    """Highest of two RSI values, ignoring a missing one (NaN when both are missing - no warning)."""
    vals = [v for v in (a, b) if not np.isnan(v)]
    return max(vals) if vals else np.nan


def _rsi_min(a, b):
    vals = [v for v in (a, b) if not np.isnan(v)]
    return min(vals) if vals else np.nan


def time_utc(ms):
    return f"{(ms // H) % 24:02d}:{(ms // 60_000) % 60:02d}"


@dataclass
class Signal:
    setup: str                 # "FVG" or "SWEEP"
    side: str                  # "long" / "short"
    time: int                  # ms, close time of the 5m candle that triggered
    entry: float               # reference price (the trigger candle's close)
    stop: float
    target: float
    reasons: dict = field(default_factory=dict)

    @property
    def rr(self):
        """Reward:risk AFTER fees and slippage (what actually lands in the account)."""
        return net_rr(self.entry, self.stop, self.target)


def rsi(closes, n=14):
    """Standard RSI with Wilder smoothing (same as the terminal's RSI panel)."""
    c = np.asarray(closes, dtype=float)
    out = np.full(len(c), np.nan)
    if len(c) <= n:
        return out
    d = np.diff(c)
    g, l = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    ag, al = g[:n].mean(), l[:n].mean()
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(c)):
        ag = (ag * (n - 1) + g[i - 1]) / n
        al = (al * (n - 1) + l[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def swings(df, k):
    """Confirmed swing highs/lows: (time the swing became confirmed, price)."""
    hi, lo, ts = df["high"].to_numpy(), df["low"].to_numpy(), df["timestamp"].to_numpy()
    tf = int(ts[1] - ts[0]) if len(ts) > 1 else 0
    highs, lows = [], []
    for j in range(k, len(df) - k):
        if hi[j] == hi[j - k:j + k + 1].max() and hi[j] > hi[j - k:j].max():
            highs.append((int(ts[j + k] + tf), float(hi[j]), int(ts[j])))
        if lo[j] == lo[j - k:j + k + 1].min() and lo[j] < lo[j - k:j].min():
            lows.append((int(ts[j + k] + tf), float(lo[j]), int(ts[j])))
    return highs, lows


class Context:
    """Everything the rules need, built from data frames. Works the same for history and live.

    c5/c15/c1h/c4h: closed candles with columns timestamp, open, high, low, close, volume.
    delta: dict {5m candle start ms: futures buy-minus-sell, in coins of `coin`}
    funding: sorted list of (ms, % per 8h)
    book_at(t_ms, price): list of (side, bucket_price, btc) for the order book around time t, or None
    """

    def __init__(self, c5, c15, c1h, c4h, delta=None, funding=None, book_at=None, use_walls=True, use_delta=True,
                 use_funding=True, cfg=CONFIG, timing=None, armed=None, coin="BTC"):
        self.cfg = cfg
        self.coin = coin              # which coin these candles are (delta is measured in this coin)
        self.timing = timing          # optional rsi_timing.RsiTiming gate (Bot 3); None = Bot 1 exactly as before
        self.armed = armed if armed is not None else []   # Bot 3: setups waiting for the RSI turn (owner keeps this list)
        self.blocked = []             # setups the gate gave up on during the last evaluate() call
        self.c5 = c5.reset_index(drop=True)
        self.t5 = self.c5["timestamp"].to_numpy()
        self.o, self.h, self.l, self.c = (self.c5[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        self.rsi = rsi(self.c)
        tr = np.maximum(self.h - self.l, np.maximum(abs(self.h - np.roll(self.c, 1)), abs(self.l - np.roll(self.c, 1))))
        tr[0] = self.h[0] - self.l[0]
        self.atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()   # Wilder ATR(14)
        self.delta = delta or {}
        self.funding = funding or []
        self._fund_t = np.array([f[0] for f in self.funding]) if self.funding else np.array([])
        self.book_at = book_at
        self.use_walls, self.use_delta, self.use_funding = use_walls, use_delta, use_funding
        self.c15, self.c1h, self.c4h = c15.reset_index(drop=True), c1h.reset_index(drop=True), c4h.reset_index(drop=True)
        k = cfg["swing_lookback"]
        self.sw15_hi, self.sw15_lo = swings(self.c15, k)
        self.sw1h_hi, self.sw1h_lo = swings(self.c1h, k)
        self._swt = {name: np.array([x[0] for x in lst], dtype=np.int64) for name, lst in
                     (("15h", self.sw15_hi), ("15l", self.sw15_lo), ("1hh", self.sw1h_hi), ("1hl", self.sw1h_lo))}
        self.fvgs = self._find_fvgs()
        self._fvg_t = np.array([f[0] for f in self.fvgs], dtype=np.int64)
        self._c4_t = self.c4h["timestamp"].to_numpy()

    def _recent(self, name, lst, t, span):
        """Swing points confirmed in (t - span, t] - found by binary search instead of scanning everything."""
        arr = self._swt[name]
        a, b = np.searchsorted(arr, t - span, side="right"), np.searchsorted(arr, t, side="right")
        return [p for _, p, _ in lst[a:b]]

    # ---------- building blocks ----------
    def _find_fvgs(self):
        """15m fair value gaps: (formed_ms, side, bottom, top). Bullish: high[j-2] < low[j]."""
        out = []
        c = self.c15
        hi, lo, ts = c["high"].to_numpy(), c["low"].to_numpy(), c["timestamp"].to_numpy()
        for j in range(2, len(c)):
            formed = int(ts[j] + 15 * 60_000)          # usable once candle j has closed
            if hi[j - 2] < lo[j]:
                out.append((formed, "long", float(hi[j - 2]), float(lo[j])))
            if lo[j - 2] > hi[j]:
                out.append((formed, "short", float(hi[j]), float(lo[j - 2])))
        return out

    def funding_at(self, t):
        if not len(self._fund_t):
            return None
        i = np.searchsorted(self._fund_t, t, side="right") - 1
        return self.funding[i][1] if i >= 0 else None

    def session_levels(self, i, completed_only=False):
        """Highs/lows of the latest Asia/London/NY sessions and the previous UTC day, using candles before i.
        completed_only=True leaves out sessions still running (used for targets: liquidity left by earlier sessions)."""
        t = int(self.t5[i])
        levels = []
        day0 = t - t % D
        for name, s, e in SESSIONS:
            start = day0 + s * H
            if start > t:
                start -= D
            running = start + (e - s) * H > t
            if completed_only and running:
                continue
            end = min(start + (e - s) * H, t)
            a, b = np.searchsorted(self.t5, start), np.searchsorted(self.t5, end)
            b = min(b, i)                               # never include the candle being evaluated
            if b > a:
                levels.append((name, float(self.h[a:b].max()), float(self.l[a:b].min())))
        a, b = np.searchsorted(self.t5, day0 - D), np.searchsorted(self.t5, day0)
        if b > a:
            levels.append(("Prev day", float(self.h[a:b].max()), float(self.l[a:b].min())))
        return levels

    def trend(self, t):
        """+1 up, -1 down, 0 unclear - from closed 4h and 1h candles before t."""
        n = np.searchsorted(self._c4_t, t - 4 * H, side="right")       # 4h candles closed by t
        if n < 6:
            return 0
        c4 = self.c4h.iloc[n - 6:n]
        mid = (c4["high"].max() + c4["low"].min()) / 2
        last = c4["close"].iloc[-1]
        lows = self._recent("1hl", self.sw1h_lo, t, 10 * D)[-2:]
        highs = self._recent("1hh", self.sw1h_hi, t, 10 * D)[-2:]
        if last > mid and len(lows) == 2 and lows[1] > lows[0]:
            return 1
        if last < mid and len(highs) == 2 and highs[1] < highs[0]:
            return -1
        return 0

    def walls(self, t, price, side):
        """[(bucket_price, btc)] walls of the given side ('bid'/'ask') around time t."""
        if not self.book_at:
            return None
        book = self.book_at(t, price)
        if book is None:
            return None
        return [(p, z) for sd, p, z in book if sd == side and z >= self.cfg["wall_btc"]]

    def liquidity(self, t, price, side, lo, hi):
        book = self.book_at(t, price) if self.book_at else None
        if book is None:
            return None
        return sum(z for sd, p, z in book if sd == side and lo <= p < hi)

    def biggest_cluster(self, t, price, side, lo, hi):
        book = self.book_at(t, price) if self.book_at else None
        if book is None:
            return None
        cands = [(z, p) for sd, p, z in book if sd == side and lo <= p < hi and z >= self.cfg["target_cluster_btc"]]
        return max(cands)[1] if cands else None

    def widen(self, i, entry, stop, side):
        """Push the stop out to at least min_stop_atr x ATR if the structure-based stop is closer."""
        k = self.cfg["min_stop_atr"]
        if not k:
            return stop
        far = k * float(self.atr[i])
        return min(stop, entry - far) if side == "long" else max(stop, entry + far)

    def in_hours(self, t):
        h = (t // H) % 24
        lo, hi = self.cfg["trade_hours_utc"]
        return lo <= h < hi

    # ---------- the two setups ----------
    def evaluate(self, i):
        """Signals produced when 5m candle i closes."""
        cfg = self.cfg
        t_close = int(self.t5[i]) + 5 * 60_000
        if not self.in_hours(int(self.t5[i])):
            return []
        d = self.delta.get(int(self.t5[i]))
        if self.use_delta and d is None:
            return []                                   # no delta data for this candle -> can't confirm
        out = []
        out += self._fvg(i, t_close, d)
        out += self._sweep(i, t_close, d)
        self.blocked = []
        if self.timing is not None:
            out = self._rsi_gate(i, t_close, out)
        return out

    def _rsi_gate(self, i, t_close, new):
        """Bot 3: a Bot 1 setup waits ("armed") until the learned RSI-turn requirement is met, then enters at that
        candle's price. Cancelled if price reaches the stop or target first, if the learned waiting window runs out,
        or if reward:risk after costs is no longer good enough at the later price."""
        price = float(self.c[i])
        for sig in new:                                   # newest version of a setup replaces an older one
            self.armed[:] = [a for a in self.armed if (a["sig"].setup, a["sig"].side) != (sig.setup, sig.side)]
            win = self.timing.wait_window(t_close)
            self.armed.append(dict(sig=sig, t=t_close, until=t_close + (win or 0)))
        ready, keep = [], []
        for a in self.armed:
            sig, short = a["sig"], a["sig"].side == "short"
            a0 = int(np.searchsorted(self.t5, a["t"]))   # first candle that started after the setup appeared
            if a0 <= i:
                hh, ll = float(self.h[a0:i + 1].max()), float(self.l[a0:i + 1].min())
                hit = (hh >= sig.stop or ll <= sig.target) if short else (ll <= sig.stop or hh >= sig.target)
                if hit:
                    sig.reasons["gate"] = "cancelled - price reached the stop/target while waiting for the RSI turn"
                    self.blocked.append(sig)
                    continue
            ok, why = self.timing.check(t_close, sig.side, price=price)
            waited = (t_close - a["t"]) // 60_000
            if ok:
                go = Signal(sig.setup, sig.side, t_close, price, sig.stop, sig.target,
                            dict(sig.reasons, **why, waited=f"{waited} min", setup_price=round(sig.entry, 1)))
                risk_ok = (go.stop - price > 0) if short else (price - go.stop > 0)
                tgt_ok = go.target < price if short else go.target > price
                if risk_ok and tgt_ok and go.rr >= self.cfg["min_rr"]:
                    ready.append(go)
                else:
                    sig.reasons.update(why, gate=f"RSI turned after {waited} min but reward:risk at ${price:,.0f} was too low")
                    self.blocked.append(sig)
            elif t_close >= a["until"]:
                sig.reasons.update(why, gate=f"expired - no qualifying RSI turn within {waited} min")
                self.blocked.append(sig)
            else:
                keep.append(a)
        self.armed[:] = keep
        return ready

    def _fvg(self, i, t_close, d):
        cfg, B = self.cfg, self.cfg["bucket"]
        o, h, l, c = self.o[i], self.h[i], self.l[i], self.c[i]
        tr = self.trend(int(self.t5[i]))
        if tr == 0:
            return []
        side = "long" if tr > 0 else "short"
        if self.use_funding:
            f = self.funding_at(t_close)
            if f is None or (side == "long" and f > cfg["funding_limit"]) or (side == "short" and f < -cfg["funding_limit"]):
                return []
        if self.use_delta and ((side == "long" and d <= 0) or (side == "short" and d >= 0)):
            return []
        t0 = int(self.t5[i])
        a_, b_ = np.searchsorted(self._fvg_t, t0 - cfg["fvg_max_age_h"] * H), np.searchsorted(self._fvg_t, t0, side="right")
        for formed, s, bot, top in reversed(self.fvgs[a_:b_]):
            if s != side:
                continue
            # still unfilled? (no 5m close beyond the far side since it formed)
            a = np.searchsorted(self.t5, formed)
            if side == "long":
                if a < i and self.c[a:i].min() < bot:
                    continue
                if not (l <= top and c > top and l >= bot - cfg["wall_near"]):
                    continue
            else:
                if a < i and self.c[a:i].max() > top:
                    continue
                if not (h >= bot and c < bot and h <= top + cfg["wall_near"]):
                    continue
            wall = None
            if self.use_walls:
                ws = self.walls(t0, c, "bid" if side == "long" else "ask")
                if not ws:
                    continue
                near = [(p, z) for p, z in ws if bot - cfg["wall_near"] <= p + B / 2 <= top + cfg["wall_near"]]
                if not near:
                    continue
                wall = max(near, key=lambda w: w[1])
            stop, target, risk = self._fvg_plan(i, side, bot, top, wall)
            sig = Signal("FVG", side, t_close, float(c), float(stop), float(target),
                         dict(gap=f"{bot:,.0f}-{top:,.0f}", wall=f"{wall[1]:.1f} BTC @ {wall[0]:,.0f}" if wall else "n/a",
                              delta=round(d, 1) if d is not None else None, trend="up" if tr > 0 else "down"))
            if risk > 0 and sig.rr >= cfg["min_rr"]:
                return [sig]
        return []

    def _fvg_plan(self, i, side, bot, top, wall):
        """Stop, target and risk for an FVG entry at candle i's close."""
        cfg, B, c = self.cfg, self.cfg["bucket"], self.c[i]
        cost = round_trip_cost(c, cfg)
        if side == "long":
            stop = self.widen(i, c, min(bot, wall[0] if wall else bot) - cfg["stop_buffer"], "long")
            risk = c - stop
            highs = [hh for _, hh, _ in self.session_levels(i, completed_only=True) if hh > c]
            target = min([c + cfg["default_rr"] * (risk + cost) + cost] + highs)     # 2R after costs
        else:
            stop = self.widen(i, c, max(top, (wall[0] + B) if wall else top) + cfg["stop_buffer"], "short")
            risk = stop - c
            lows = [ll for _, _, ll in self.session_levels(i, completed_only=True) if ll < c]
            target = max([c - cfg["default_rr"] * (risk + cost) - cost] + lows)
        return stop, target, risk

    def _sweep_plan(self, i, side, wall):
        """Stop and target for a sweep entry at candle i's close."""
        cfg, B = self.cfg, self.cfg["bucket"]
        h, l, c, t0 = self.h[i], self.l[i], self.c[i], int(self.t5[i])
        target = None
        if side == "short":
            if self.use_walls and wall:
                cl = self.biggest_cluster(t0, c, "bid", c * (1 - cfg["target_search"]), c)
                if cl is not None:
                    target = cl + B + cfg["target_buffer"]
            stop = self.widen(i, c, max(h, (wall[0] + B) if wall else h) + cfg["stop_buffer"], "short")
            if target is None:
                lows = [ll for _, _, ll in self.session_levels(i, completed_only=True) if ll < c]
                target = max(lows) if lows else c - cfg["default_rr"] * (stop - c + round_trip_cost(c, cfg)) - round_trip_cost(c, cfg)
        else:
            if self.use_walls and wall:
                cl = self.biggest_cluster(t0, c, "ask", c, c * (1 + cfg["target_search"]))
                if cl is not None:
                    target = cl - cfg["target_buffer"]
            stop = self.widen(i, c, min(l, wall[0] if wall else l) - cfg["stop_buffer"], "long")
            if target is None:
                highs = [hh for _, hh, _ in self.session_levels(i, completed_only=True) if hh > c]
                target = min(highs) if highs else c + cfg["default_rr"] * (c - stop + round_trip_cost(c, cfg)) + round_trip_cost(c, cfg)
        return stop, target

    def _sweep_levels(self, i, side):
        """Liquidity levels for a sweep and the ones this candle swept (fresh: not closed beyond in the last hour)."""
        cfg, t0, h, l, c = self.cfg, int(self.t5[i]), self.h[i], self.l[i], self.c[i]
        sess = self.session_levels(i)
        lb = slice(max(0, i - cfg["sweep_fresh_bars"]), i)
        empty = lb.stop == lb.start
        if side == "short":
            levels = [hh for _, hh, _ in sess] + self._recent("15h", self.sw15_hi, t0, D) + self._recent("1hh", self.sw1h_hi, t0, 2 * D)
            fresh = [L for L in levels if empty or self.c[lb].max() < L]
            return fresh, [L for L in fresh if h > L > c]
        levels = [ll for _, _, ll in sess] + self._recent("15l", self.sw15_lo, t0, D) + self._recent("1hl", self.sw1h_lo, t0, 2 * D)
        fresh = [L for L in levels if empty or self.c[lb].min() > L]
        return fresh, [L for L in fresh if l < L < c]

    def _sweep(self, i, t_close, d):
        cfg, B = self.cfg, self.cfg["bucket"]
        h, l, c = self.h[i], self.l[i], self.c[i]
        t0 = int(self.t5[i])
        r_now, r_prev = self.rsi[i], self.rsi[i - 1] if i > 0 else np.nan
        out = []
        for side in ("short", "long"):
            if side == "short":
                swept = self._sweep_levels(i, "short")[1]
                if not swept:
                    continue
                L = max(swept)
                if not (_rsi_max(r_now, r_prev) >= cfg["rsi_overbought"]):
                    continue
                if self.use_delta and not d < 0:
                    continue
                wall, target = None, None
                if self.use_walls:
                    ws = self.walls(t0, c, "ask")
                    if not ws:
                        continue
                    held = [(p, z) for p, z in ws if L - cfg["wall_near"] <= p <= h + cfg["wall_near"] and p + B >= h]
                    if not held:
                        continue
                    wall = max(held, key=lambda w: w[1])
                    wall_top = wall[0] + B
                    above = self.liquidity(t0, c, "ask", wall_top, wall_top * (1 + cfg["exhaust_band"]))
                    below = self.liquidity(t0, c, "bid", c * (1 - cfg["exhaust_band"]), c)
                    if above is None or below is None or not above < below:
                        continue
                stop, target = self._sweep_plan(i, "short", wall)
            else:
                swept = self._sweep_levels(i, "long")[1]
                if not swept:
                    continue
                L = min(swept)
                if not (_rsi_min(r_now, r_prev) <= cfg["rsi_oversold"]):
                    continue
                if self.use_delta and not d > 0:
                    continue
                wall, target = None, None
                if self.use_walls:
                    ws = self.walls(t0, c, "bid")
                    if not ws:
                        continue
                    held = [(p, z) for p, z in ws if l - cfg["wall_near"] <= p + B <= L + cfg["wall_near"] and p <= l]
                    if not held:
                        continue
                    wall = max(held, key=lambda w: w[1])
                    below = self.liquidity(t0, c, "bid", wall[0] * (1 - cfg["exhaust_band"]), wall[0])
                    above = self.liquidity(t0, c, "ask", c, c * (1 + cfg["exhaust_band"]))
                    if above is None or below is None or not below < above:
                        continue
                stop, target = self._sweep_plan(i, "long", wall)
            sig = Signal("SWEEP", side, t_close, float(c), float(stop), float(target),
                         dict(level=round(L, 1), wall=f"{wall[1]:.1f} BTC @ {wall[0]:,.0f}" if wall else "n/a",
                              rsi=round(float(_rsi_max(r_now, r_prev) if side == "short" else _rsi_min(r_now, r_prev)), 1),
                              delta=round(d, 1) if d is not None else None))
            if abs(sig.entry - sig.stop) > 0 and sig.rr >= cfg["min_rr"] and (
                    (side == "short" and sig.target < sig.entry) or (side == "long" and sig.target > sig.entry)):
                out.append(sig)
        return out


    # ---------- live checklist (what's met / not met) ----------
    def diagnose(self, i):
        """Every entry condition for candle i, as the bot judged it - for the terminal's checklist.
        Returns [{setup, side, title, ready, checks: [{name, ok, detail}]}]. ok is True/False, or None when a step
        can't be judged until an earlier one passes. ready == evaluate(i) would produce that setup/side
        (checked by test_checklist.py)."""
        cfg = self.cfg
        t0 = int(self.t5[i])
        t_close = t0 + 5 * 60_000
        lo_h, hi_h = cfg["trade_hours_utc"]
        common = [_chk(f"Trading hours ({lo_h:02d}:00-{hi_h:02d}:00 UTC)", self.in_hours(t0),
                       f"candle {time_utc(t0)} UTC")]
        d = self.delta.get(t0)
        if self.use_delta:
            common.append(_chk("Futures delta reported for this candle", d is not None,
                               f"{d:+.1f} {self.coin}" if d is not None else "no data for this candle"))
        cards = [self._diag_fvg(i, t0, t_close, d, common)] + [self._diag_sweep(i, t0, d, common, sd) for sd in ("short", "long")]
        for card in cards:
            card["ready"] = all(ch["ok"] is True for ch in card["checks"])
        return cards

    def _diag_fvg(self, i, t0, t_close, d, common):
        cfg, B = self.cfg, self.cfg["bucket"]
        h, l, c = self.h[i], self.l[i], self.c[i]
        tr = self.trend(t0)
        side = "long" if tr > 0 else "short" if tr < 0 else None
        n = np.searchsorted(self._c4_t, t0 - 4 * H, side="right")
        if n >= 6:
            c4 = self.c4h.iloc[n - 6:n]
            mid, last = (c4["high"].max() + c4["low"].min()) / 2, c4["close"].iloc[-1]
            lows = self._recent("1hl", self.sw1h_lo, t0, 10 * D)[-2:]
            highs = self._recent("1hh", self.sw1h_hi, t0, 10 * D)[-2:]
            lows_txt = "rising" if len(lows) == 2 and lows[1] > lows[0] else "not rising"
            highs_txt = "falling" if len(highs) == 2 and highs[1] < highs[0] else "not falling"
            tdetail = (f"4h close {last:,.0f} {'above' if last > mid else 'below'} 24h middle {mid:,.0f}; "
                       f"1h swing lows {lows_txt}, highs {highs_txt}")
        else:
            tdetail = "not enough 4h history yet"
        checks = list(common)
        checks.append(_chk("Higher-timeframe trend is clear", tr != 0,
                           (f"{'UP' if tr > 0 else 'DOWN'} - " if tr else "unclear - ") + tdetail))
        if self.use_funding:
            f = self.funding_at(t_close)
            lim = cfg["funding_limit"]
            if f is None:
                checks.append(_chk("Funding not crowded", False, "no funding data"))
            elif side is None:
                checks.append(_chk("Funding not crowded", None, f"{f:+.4f}%/8h - judged once the trend is clear"))
            else:
                ok = f <= lim if side == "long" else f >= -lim
                checks.append(_chk("Funding not crowded", ok, f"{f:+.4f}%/8h (longs need <= +{lim}%, shorts >= -{lim}%)"))
        if self.use_delta:
            if side is None or d is None:
                checks.append(_chk("Delta agrees with the trend", None, "needs a clear trend and delta data"))
            else:
                checks.append(_chk("Delta agrees with the trend", d > 0 if side == "long" else d < 0,
                                   f"{d:+.1f} {self.coin} ({'buyers' if d > 0 else 'sellers'} in control)"))
        later = ["Unfilled 15m gap in the trend direction (last 24h)", "5m candle dipped into the gap and closed back out"] + \
                (["25+ BTC wall within $50 of the gap"] if self.use_walls else []) + [f"Reward:risk >= {cfg['min_rr']} after costs"]
        if side is None:
            checks += [_chk(nm, None, "needs a clear trend first") for nm in later]
            return dict(setup="FVG", side=None, title="Wall-backed FVG", checks=checks)
        a_, b_ = np.searchsorted(self._fvg_t, t0 - cfg["fvg_max_age_h"] * H), np.searchsorted(self._fvg_t, t0, side="right")
        unfilled = []
        for formed, sd, bot, top in reversed(self.fvgs[a_:b_]):
            if sd != side:
                continue
            a = np.searchsorted(self.t5, formed)
            if a < i and (self.c[a:i].min() < bot if side == "long" else self.c[a:i].max() > top):
                continue
            unfilled.append((bot, top))
        if unfilled:
            near = min(unfilled, key=lambda g: min(abs(c - g[0]), abs(c - g[1])))
            gdetail = f"{len(unfilled)} open - nearest {near[0]:,.0f}-{near[1]:,.0f}"
        else:
            gdetail = f"no unfilled {'bullish' if side == 'long' else 'bearish'} gap in the last {cfg['fvg_max_age_h']}h"
        checks.append(_chk(later[0], bool(unfilled), gdetail))
        if side == "long":
            trig = [g for g in unfilled if l <= g[1] and c > g[1] and l >= g[0] - cfg["wall_near"]]
        else:
            trig = [g for g in unfilled if h >= g[0] and c < g[0] and h <= g[1] + cfg["wall_near"]]
        if not unfilled:
            checks.append(_chk(later[1], None, "needs an open gap first"))
        elif trig:
            checks.append(_chk(later[1], True, f"tagged {trig[0][0]:,.0f}-{trig[0][1]:,.0f} and closed {c:,.0f}"))
        else:
            g = near
            where = (f"low {l:,.0f}, close {c:,.0f}" if side == "long" else f"high {h:,.0f}, close {c:,.0f}")
            checks.append(_chk(later[1], False, f"{where} vs gap {g[0]:,.0f}-{g[1]:,.0f}"))
        passing = [(g, None) for g in trig]
        if self.use_walls:
            if not trig:
                checks.append(_chk(later[2], None, "checked when a candle triggers"))
                passing = []
            else:
                ws = self.walls(t0, c, "bid" if side == "long" else "ask")
                passing = []
                for g in trig:
                    nr = [(p, z) for p, z in (ws or []) if g[0] - cfg["wall_near"] <= p + B / 2 <= g[1] + cfg["wall_near"]]
                    if nr:
                        passing.append((g, max(nr, key=lambda w: w[1])))
                if ws is None:
                    wdetail = "no order book data for this candle"
                elif passing:
                    w = passing[0][1]
                    wdetail = f"{w[1]:.1f} BTC {'bid' if side == 'long' else 'ask'} wall @ {w[0]:,.0f}"
                else:
                    wdetail = f"no {cfg['wall_btc']:.0f}+ BTC {'bid' if side == 'long' else 'ask'} wall near the gap"
                checks.append(_chk(later[2], bool(passing), wdetail))
        if not passing:
            checks.append(_chk(later[-1], None, "worked out once the steps above pass"))
        else:
            best = None
            for g, w in passing:
                stop, target, risk = self._fvg_plan(i, side, g[0], g[1], w)
                rr = net_rr(float(c), float(stop), float(target), cfg)
                cand = (risk > 0 and rr >= cfg["min_rr"], rr, stop, target)
                if best is None or cand[:2] > best[:2]:
                    best = cand
            checks.append(_chk(later[-1], best[0], f"{best[1]:.2f} - stop {best[2]:,.0f}, target {best[3]:,.0f}"))
        return dict(setup="FVG", side=side, title="Wall-backed FVG", checks=checks)

    def _diag_sweep(self, i, t0, d, common, side):
        cfg, B = self.cfg, self.cfg["bucket"]
        h, l, c = self.h[i], self.l[i], self.c[i]
        short = side == "short"
        fresh, swept = self._sweep_levels(i, side)
        checks = list(common)
        if swept:
            L = max(swept) if short else min(swept)
            sdetail = f"wick {'above' if short else 'below'} {L:,.0f}, closed back at {c:,.0f}"
        else:
            L = None
            beyond = [x for x in fresh if (x > c if short else x < c)]
            if beyond:
                n_ = min(beyond) if short else max(beyond)
                sdetail = f"nearest fresh level {n_:,.0f} ({'+' if short else '-'}${abs(n_ - c):,.0f} away)"
            else:
                sdetail = f"no fresh level {'above' if short else 'below'} price"
        checks.append(_chk(f"Swept a {'high' if short else 'low'} and closed back", bool(swept), sdetail))
        r_now, r_prev = self.rsi[i], self.rsi[i - 1] if i > 0 else np.nan
        rv = _rsi_max(r_now, r_prev) if short else _rsi_min(r_now, r_prev)
        need = cfg["rsi_overbought"] if short else cfg["rsi_oversold"]
        rok = bool(rv >= need) if short else bool(rv <= need)
        checks.append(_chk(f"RSI(14) 5m {'>=' if short else '<='} {need:.0f} (this or last candle)", rok,
                           f"{rv:.1f}" if not np.isnan(rv) else "not enough data"))
        if self.use_delta:
            if d is None:
                checks.append(_chk(f"Delta {'negative' if short else 'positive'}", None, "no delta data"))
            else:
                checks.append(_chk(f"Delta {'negative' if short else 'positive'}", d < 0 if short else d > 0, f"{d:+.1f} {self.coin}"))
        wall, gate_ok = None, bool(swept)
        if self.use_walls:
            wname = f"{cfg['wall_btc']:.0f}+ BTC {'ask' if short else 'bid'} wall held the wick"
            ename = "Exhausted: less liquidity beyond the wall than behind price"
            if not swept:
                checks += [_chk(wname, None, "checked when a level is swept"), _chk(ename, None, "needs the wall first")]
                gate_ok = False
            else:
                ws = self.walls(t0, c, "ask" if short else "bid")
                if short:
                    held = [(p, z) for p, z in (ws or []) if L - cfg["wall_near"] <= p <= h + cfg["wall_near"] and p + B >= h]
                else:
                    held = [(p, z) for p, z in (ws or []) if l - cfg["wall_near"] <= p + B <= L + cfg["wall_near"] and p <= l]
                wall = max(held, key=lambda w: w[1]) if held else None
                checks.append(_chk(wname, wall is not None,
                                   "no order book data" if ws is None else
                                   (f"{wall[1]:.1f} BTC @ {wall[0]:,.0f}" if wall else "no qualifying wall at the sweep")))
                if wall is None:
                    checks.append(_chk(ename, None, "needs the wall first"))
                    gate_ok = False
                else:
                    if short:
                        wt = wall[0] + B
                        beyond = self.liquidity(t0, c, "ask", wt, wt * (1 + cfg["exhaust_band"]))
                        behind = self.liquidity(t0, c, "bid", c * (1 - cfg["exhaust_band"]), c)
                    else:
                        beyond = self.liquidity(t0, c, "bid", wall[0] * (1 - cfg["exhaust_band"]), wall[0])
                        behind = self.liquidity(t0, c, "ask", c, c * (1 + cfg["exhaust_band"]))
                    eok = beyond is not None and behind is not None and beyond < behind
                    checks.append(_chk(ename, eok, "no order book data" if beyond is None or behind is None else
                                       f"{beyond:.0f} BTC beyond the wall vs {behind:.0f} BTC behind price"))
                    gate_ok = eok
        rname = f"Reward:risk >= {cfg['min_rr']} after costs"
        if not gate_ok:
            checks.append(_chk(rname, None, "worked out once the steps above pass"))
        else:
            stop, target = self._sweep_plan(i, side, wall)
            rr = net_rr(float(c), float(stop), float(target), cfg)
            ok = abs(c - stop) > 0 and rr >= cfg["min_rr"] and (target < c if short else target > c)
            checks.append(_chk(rname, bool(ok), f"{rr:.2f} - stop {stop:,.0f}, target {target:,.0f}"))
        return dict(setup="SWEEP", side=side, title=f"Sweep & reversal ({side})", checks=checks)


def round_trip_cost(price, cfg=CONFIG):
    """$ per BTC for fees on entry + exit and slippage on both fills."""
    return price * (2 * cfg["fee_pct"] + 2 * cfg["slippage_pct"]) / 100


def net_rr(entry, stop, target, cfg=CONFIG):
    """Reward:risk once costs are included: (reward - costs) / (risk + costs)."""
    cost = round_trip_cost(entry, cfg)
    risk = abs(entry - stop) + cost
    return (abs(target - entry) - cost) / risk if abs(entry - stop) > 0 else 0.0


def position_size(equity, entry, stop, cfg=CONFIG, costs_included_in_fill=0.0):
    """Size (in coins) so that hitting the stop - including fees and slippage - loses risk_pct of the account
    (capped by max leverage)."""
    risk_per_btc = abs(entry - stop) + round_trip_cost(entry, cfg) - costs_included_in_fill
    if abs(entry - stop) <= 0 or risk_per_btc <= 0:
        return 0.0
    qty = equity * cfg["risk_pct"] / 100 / risk_per_btc
    return min(qty, equity * cfg["max_leverage"] / entry)


def coin_of(p):
    """Trades saved before multi-coin support have no coin field - they were all BTC."""
    return p.get("coin") or "BTC"


class Book:
    """A simulated/paper account: opens trades from signals, applies fees + slippage, closes on stop/target/time.
    One account can hold trades in several coins: each trade carries its coin, exits only look at that coin's
    price, and total exposure across all coins is capped at max_leverage x equity."""

    def __init__(self, equity=10_000.0, cfg=CONFIG, setups=("FVG", "SWEEP")):
        self.cfg, self.equity, self.start, self.setups = cfg, equity, equity, setups
        self.open, self.closed = [], []

    def can_open(self, sig, coin="BTC"):
        if len(self.open) >= self.cfg["max_open"]:
            return False
        if any(coin_of(p) == coin and p["setup"] == sig.setup and p["side"] == sig.side for p in self.open):
            return False
        last = max((x["exit_time"] for x in self.closed
                    if coin_of(x) == coin and x["setup"] == sig.setup and x["side"] == sig.side), default=None)
        return last is None or sig.time - last >= self.cfg["cooldown_min"] * 60_000

    def exposure(self):
        """Notional (USD) of everything open, at entry prices."""
        return sum(p["entry"] * p["qty"] for p in self.open)

    def enter(self, sig, price, t, coin="BTC"):
        cfg = self.cfg
        slip = price * cfg["slippage_pct"] / 100
        fill = price + slip if sig.side == "long" else price - slip
        # keep the planned stop/target; skip if the fill already went past them or R:R (after costs) got too poor
        self.reject = None                                # why the last enter() refused (for the activity log)
        if (sig.side == "long" and not sig.stop < fill < sig.target) or (sig.side == "short" and not sig.target < fill < sig.stop):
            self.reject = "price had already moved past the stop or target by the time it could fill"
            return None
        if net_rr(fill, sig.stop, sig.target, cfg) < cfg["min_rr"]:
            self.reject = f"reward:risk fell below {cfg['min_rr']} at the fill price (after slippage and fees)"
            return None
        entry_slip = abs(fill - price)                    # already paid by filling worse than the price
        qty = position_size(self.equity, fill, sig.stop, cfg, costs_included_in_fill=0.0)
        room = self.equity * cfg["max_leverage"] - self.exposure()      # account-wide leverage cap across coins
        qty = min(qty, max(0.0, room) / fill)
        if qty <= 0 or qty * fill < 1.0:
            self.reject = f"account exposure cap reached ({cfg['max_leverage']:g}x equity across all coins)"
            return None
        fee = fill * qty * cfg["fee_pct"] / 100
        risk_usd = (abs(fill - sig.stop) + round_trip_cost(fill, cfg)) * qty      # all-in loss if stopped out
        pos = dict(coin=coin, setup=sig.setup, side=sig.side, entry_time=int(t), entry=fill, stop=sig.stop, target=sig.target,
                   qty=qty, fees=fee, risk_usd=risk_usd, reasons=sig.reasons, signal_time=sig.time,
                   planned_rr=net_rr(fill, sig.stop, sig.target, cfg), entry_slip=entry_slip)
        self.open.append(pos)
        return pos

    def exit(self, pos, price, t, why):
        cfg = self.cfg
        slip = price * cfg["slippage_pct"] / 100
        fill = price - slip if pos["side"] == "long" else price + slip
        gross = (fill - pos["entry"]) * pos["qty"] * (1 if pos["side"] == "long" else -1)
        fees = pos["fees"] + fill * pos["qty"] * cfg["fee_pct"] / 100
        pnl = gross - fees
        self.equity += pnl
        done = dict(pos, exit_time=int(t), exit=fill, why=why, fees=fees, pnl=pnl,
                    r=pnl / pos["risk_usd"] if pos["risk_usd"] else 0.0, equity_after=self.equity)
        self.open.remove(pos)
        self.closed.append(done)
        return done

    def on_candle(self, t, high, low, close, coin=None):
        """Check open trades against one candle. If stop and target are both touched, assume the stop (conservative).
        coin: only trades in that coin (None = all - single-coin use)."""
        for pos in list(self.open):
            if coin is not None and coin_of(pos) != coin:
                continue
            long = pos["side"] == "long"
            hit_stop = low <= pos["stop"] if long else high >= pos["stop"]
            hit_tgt = high >= pos["target"] if long else low <= pos["target"]
            if hit_stop:
                self.exit(pos, pos["stop"], t, "stop")
            elif hit_tgt:
                self.exit(pos, pos["target"], t, "target")
            elif t - pos["entry_time"] >= self.cfg["max_hold_h"] * H:
                self.exit(pos, close, t, "time")

    def on_price(self, t, price, coin=None):
        """Live version: check open trades in `coin` against its latest price."""
        self.on_candle(t, price, price, price, coin)

    def stats(self):
        tr = self.closed
        wins = [x for x in tr if x["pnl"] > 0]
        gross_win = sum(x["pnl"] for x in wins)
        gross_loss = -sum(x["pnl"] for x in tr if x["pnl"] <= 0)
        eq = [self.start] + [x["equity_after"] for x in tr]
        peak, mdd = eq[0], 0.0
        for e in eq:
            peak = max(peak, e)
            mdd = max(mdd, (peak - e) / peak * 100)
        out = dict(trades=len(tr), wins=len(wins), win_rate=len(wins) / len(tr) * 100 if tr else 0.0,
                   pnl=self.equity - self.start, return_pct=(self.equity / self.start - 1) * 100,
                   profit_factor=gross_win / gross_loss if gross_loss else (float("inf") if gross_win else 0.0),
                   avg_r=sum(x["r"] for x in tr) / len(tr) if tr else 0.0, max_drawdown_pct=mdd, equity=self.equity)
        for setup in self.setups:
            s = [x for x in tr if x["setup"] == setup]
            out[setup] = dict(trades=len(s), win_rate=sum(x["pnl"] > 0 for x in s) / len(s) * 100 if s else 0.0,
                              pnl=sum(x["pnl"] for x in s), avg_r=sum(x["r"] for x in s) / len(s) if s else 0.0)
        by_coin = {}
        for x in tr:
            g = by_coin.setdefault(coin_of(x), dict(trades=0, wins=0, pnl=0.0, r=0.0))
            g["trades"] += 1
            g["wins"] += x["pnl"] > 0
            g["pnl"] += x["pnl"]
            g["r"] += x["r"]
        for g in by_coin.values():
            g["win_rate"] = g["wins"] / g["trades"] * 100
            g["avg_r"] = g["r"] / g["trades"]
        out["by_coin"] = by_coin
        return out
