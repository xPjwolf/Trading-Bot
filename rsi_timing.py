"""
rsi_timing.py - learned RSI-turn entry gate + range detection (used by Bot 3 = Bot 1's rules + this gate).

WHAT IT LEARNS
  On every timeframe from 15m up (15m, 30m, 1h, 4h) it finds PROMINENT swing highs and lows and keeps the ones
  where price actually swung the other way. For each of those reversals it measures how RSI(14) behaved:
      RSI speed = RSI points travelled from the RSI extreme at the swing
                  / candles it took until the reversal was confirmed
  e.g. RSI 74 at a top, down to 58 four candles later when price had dropped 1.5 ATR -> speed 4.0 points/candle.

  The REQUIREMENT is the median ("typical") speed of the most recent reversals (last 200), using only reversals
  that were already confirmed at that moment - so it keeps updating as new swings form, and the backtest never
  peeks at the future. If a trading session (Asia / London / New York) has 20+ samples of its own, that
  session's own typical speed is used; otherwise all sessions are pooled.
  Even how far back to look for the RSI extreme is learned (how many candles reversals usually take).

THE GATE
  A Bot 1 setup doesn't have to qualify on its trigger candle (a 5m rejection usually comes BEFORE the 15m RSI
  turns). It waits, and Bot 3 enters on the first 5m close where the turn meets the requirement - as long as price
  hasn't reached the stop or target, the learned waiting window (how many 15m candles reversals usually take)
  hasn't run out, and reward:risk after costs is still good enough at the new price.
  15m RSI is read the way the chart shows it: finished 15m candles plus the 15m candle still forming, priced at
  the latest 5m close (no future data). Bot 1 fires at the very start of a turn, so finished candles alone would
  almost always still sit at the RSI extreme. The forming candle counts as a whole candle, which is conservative.
  Short: RSI must be falling from its recent high at least as fast as the requirement.
  Long:  RSI must be rising from its recent low at least as fast as the requirement.

RANGE MODE
  A range = price boxed inside a band no wider than `range_width_atr` x the typical 15m candle range (median ATR
  of the last 7 days) for at least `range_min_hours`. While in a range the requirement drops to `range_factor`
  of normal. A 15m CLOSE beyond the box (by `breakout_atr` x typical ATR) ends range mode - wicks alone don't.

  range_factor: starts at 70%, then is learned from your data - how fast RSI actually turns at reversals that
  happened inside ranges compared with all reversals - and kept between 50% and 90%. backtest.py also tests
  fixed 50/60/70/80/90% so the best value on your own history can be locked in.
"""

import numpy as np

from coins import fp
import pandas as pd

import strategy as base

CFG = dict(
    gate_tfs=("15m",),          # timeframes whose RSI must meet the requirement at entry (15m or higher)
    learn_tfs=("15m", "30m", "1h", "4h"),
    pivot_bars=3,               # a swing high must be the highest of 3 candles each side...
    prominence_bars=24,         # ...and the highest of the 24 candles before it (prominent, not a blip)
    reaction_atr=1.5,           # price must then move this many ATRs the other way...
    reaction_max_bars=24,       # ...within this many candles, before retaking the swing - otherwise it wasn't a reversal
    sample_window=200,          # learn from the most recent 200 reversals per timeframe
    min_samples=20,             # below this, the gate blocks entries ("still learning")
    session_min_samples=20,
    range_width_atr=6.0,        # range box no wider than 6 x typical 15m ATR
    range_min_hours=6.0,        # ...held for at least 6 hours
    breakout_atr=0.5,           # a 15m close this far outside the box ends range mode
    range_factor=0.70,          # starting aggressive percentage
    range_factor_learn=True,    # learn it from in-range reversals (needs 15+ of them), clamped to the band below
    range_factor_bounds=(0.50, 0.90),
    range_factor_min_samples=15,
)

TF_MS = {"15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
SESSIONS = base.SESSIONS


def session_of(ms):
    h = (ms // base.H) % 24
    # overlaps go to the later session (London over Asia, New York over London)
    for name, s, e in reversed(SESSIONS):
        if s <= h < e:
            return name
    return "Asia"


def rsi_with_state(closes, n=14):
    """Same RSI as strategy.rsi, also returning Wilder's average gain/loss so a live (forming) value can be added."""
    c = np.asarray(closes, dtype=float)
    out, ag_a, al_a = (np.full(len(c), np.nan) for _ in range(3))
    if len(c) <= n:
        return out, ag_a, al_a
    d = np.diff(c)
    g, l = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    ag, al = g[:n].mean(), l[:n].mean()
    ag_a[n], al_a[n] = ag, al
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(c)):
        ag = (ag * (n - 1) + g[i - 1]) / n
        al = (al * (n - 1) + l[i - 1]) / n
        ag_a[i], al_a[i] = ag, al
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out, ag_a, al_a


def wilder_atr(h, l, c, n=14):
    pc = np.roll(c, 1)
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    tr[0] = h[0] - l[0]
    return pd.Series(tr).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


class TFData:
    """RSI, ATR and learned reversal samples for one timeframe."""

    def __init__(self, df, tf, cfg):
        self.tf, self.ms = tf, TF_MS[tf]
        df = df.reset_index(drop=True)
        self.t = df["timestamp"].to_numpy(dtype=np.int64)
        self.h, self.l, self.c = (df[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
        self.rsi, self._ag, self._al = rsi_with_state(self.c)
        self.atr = wilder_atr(self.h, self.l, self.c)
        self.samples = self._find_reversals(cfg)          # sorted by confirm time
        self.conf_t = np.array([s["confirmed"] for s in self.samples], dtype=np.int64)

    def live_rsi(self, m, price, n=14):
        """RSI of a forming candle after closed candle m, if it closed at `price` right now."""
        if m < n or np.isnan(self._ag[m]):
            return np.nan
        d = price - self.c[m]
        ag = (self._ag[m] * (n - 1) + max(d, 0.0)) / n
        al = (self._al[m] * (n - 1) + max(-d, 0.0)) / n
        return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

    def last_closed(self, t):
        """Index of the newest candle that had closed by time t (ms), or -1."""
        return int(np.searchsorted(self.t + self.ms, t, side="right")) - 1

    def _find_reversals(self, cfg):
        k, P, R, M = cfg["pivot_bars"], cfg["prominence_bars"], cfg["reaction_atr"], cfg["reaction_max_bars"]
        h, l, rsi, atr, n = self.h, self.l, self.rsi, self.atr, len(self.c)
        out = []
        for j in range(max(P, 15), n - k):
            for kind in ("high", "low"):
                if kind == "high":
                    if not (h[j] >= h[j - k:j + k + 1].max() and h[j] > h[j - P:j].max()):
                        continue
                else:
                    if not (l[j] <= l[j - k:j + k + 1].min() and l[j] < l[j - P:j].min()):
                        continue
                need = R * atr[j]
                r = None
                for b in range(j + 1, min(n, j + 1 + M)):
                    if kind == "high":
                        if h[b] > h[j]:
                            break                         # swing retaken before reversing -> not a reversal
                        if h[j] - l[b] >= need:
                            r = b; break
                    else:
                        if l[b] < l[j]:
                            break
                        if h[b] - l[j] >= need:
                            r = b; break
                if r is None:
                    continue
                w = slice(max(0, j - 3), j + 2)            # RSI extreme can lead price by a few candles (divergence)
                seg = rsi[w]
                if np.all(np.isnan(seg)):
                    continue
                e = w.start + int(np.nanargmax(seg) if kind == "high" else np.nanargmin(seg))
                if r <= e:
                    continue
                travel = (rsi[e] - rsi[r]) if kind == "high" else (rsi[r] - rsi[e])
                if not travel > 0:
                    continue
                out.append(dict(kind=kind, swing_t=int(self.t[j]), confirmed=int(self.t[max(r, j + k)] + self.ms),
                                speed=float(travel / (r - e)), bars=int(r - e), travel=float(travel),
                                session=session_of(int(self.t[j])), in_range=False, j=j))
        out.sort(key=lambda s: s["confirmed"])
        return out

    def known(self, t, window):
        """Reversals already confirmed by time t, most recent `window` of them."""
        n = int(np.searchsorted(self.conf_t, t, side="right"))
        return self.samples[max(0, n - window):n]


class RangeDetector:
    """Causal range state on 15m candles: is price boxed in, and where is the box?"""

    def __init__(self, d: TFData, cfg):
        n = len(d.c)
        typ = pd.Series(d.atr).rolling(672, min_periods=96).median().to_numpy()   # typical ATR, last 7 days
        min_bars = int(round(cfg["range_min_hours"] * 3_600_000 / d.ms))
        self.active = np.zeros(n, bool)
        self.top, self.bot = np.full(n, np.nan), np.full(n, np.nan)
        self.since = np.zeros(n, np.int64)
        start, on, top, bot, since = 0, False, 0.0, 0.0, 0
        for b in range(n):
            if np.isnan(typ[b]):
                start = b + 1
                continue
            if on:
                buf = cfg["breakout_atr"] * typ[b]
                if d.c[b] > top + buf or d.c[b] < bot - buf:
                    on, start = False, b                  # breakout: a new range can only form from here on
                else:
                    self.active[b], self.top[b], self.bot[b], self.since[b] = True, top, bot, since
                    continue
            limit = cfg["range_width_atr"] * typ[b]
            while start < b and d.h[start:b + 1].max() - d.l[start:b + 1].min() > limit:
                start += 1
            if b - start + 1 >= min_bars and d.h[start:b + 1].max() - d.l[start:b + 1].min() <= limit:
                on, top, bot, since = True, float(d.h[start:b + 1].max()), float(d.l[start:b + 1].min()), int(d.t[start])
                self.active[b], self.top[b], self.bot[b], self.since[b] = True, top, bot, since
        self.t, self.ms = d.t, d.ms

    def at(self, b):
        if b < 0 or not self.active[b]:
            return None
        return dict(top=float(self.top[b]), bot=float(self.bot[b]), since=int(self.since[b]))


class RsiTiming:
    def __init__(self, frames: dict, cfg=None):
        """frames: {"15m": df, "30m": df, "1h": df, "4h": df} of CLOSED candles (missing timeframes are skipped)."""
        self.cfg = dict(CFG, **(cfg or {}))
        self.tfs = {tf: TFData(frames[tf], tf, self.cfg) for tf in self.cfg["learn_tfs"]
                    if tf in frames and frames[tf] is not None and len(frames[tf]) > 60}
        if "15m" not in self.tfs:
            raise ValueError("RSI timing needs 15m candles")
        self.rng = RangeDetector(self.tfs["15m"], self.cfg)
        d15 = self.tfs["15m"]
        for s in d15.samples:                              # tag 15m reversals that happened inside a range
            s["in_range"] = bool(self.rng.active[s["j"] - 1]) if s["j"] > 0 else False

    # ---------- what has been learned up to time t ----------
    def requirement(self, tf, t, session=None):
        # the answer only changes when a new reversal is confirmed, so cache on (timeframe, reversals known, session)
        d = self.tfs[tf]
        key = ("req", tf, int(np.searchsorted(d.conf_t, t, side="right")), session)
        cache = self.__dict__.setdefault("_cache", {})
        if key not in cache:
            cache[key] = self._requirement(tf, t, session)
        return cache[key]

    def _requirement(self, tf, t, session=None):
        c = self.cfg
        d = self.tfs[tf]
        known = d.known(t, c["sample_window"])
        if len(known) < c["min_samples"]:
            return None
        pool = known
        if session:
            own = [s for s in d.known(t, c["sample_window"] * 3) if s["session"] == session][-c["sample_window"]:]
            if len(own) >= c["session_min_samples"]:
                pool = own
        speeds = np.array([s["speed"] for s in pool])
        bars = np.array([s["bars"] for s in pool])
        return dict(speed=float(np.median(speeds)), lookback=int(max(2, np.ceil(np.percentile(bars, 75)) + 1)),
                    n=len(pool), session=session if pool is not known else "all",
                    typical_bars=float(np.median(bars)), typical_travel=float(np.median([s["travel"] for s in pool])))

    def range_factor(self, t):
        key = ("rf", int(np.searchsorted(self.tfs["15m"].conf_t, t, side="right")))
        cache = self.__dict__.setdefault("_cache", {})
        if key not in cache:
            cache[key] = self._range_factor(t)
        return cache[key]

    def _range_factor(self, t):
        c = self.cfg
        if not c["range_factor_learn"]:
            return c["range_factor"], "fixed"
        known = self.tfs["15m"].known(t, c["sample_window"] * 3)
        inr = [s["speed"] for s in known if s["in_range"]][-c["sample_window"]:]
        if len(inr) < c["range_factor_min_samples"] or not known:
            return c["range_factor"], f"default (only {len(inr)} in-range reversals so far)"
        allm = np.median([s["speed"] for s in known[-c["sample_window"]:]])
        lo, hi = c["range_factor_bounds"]
        return float(np.clip(np.median(inr) / allm, lo, hi)), f"learned from {len(inr)} in-range reversals"

    def range_at(self, t):
        return self.rng.at(self.tfs["15m"].last_closed(t))

    # ---------- the gate ----------
    def current_speed(self, tf, t, side, lookback, price=None):
        """RSI speed right now: how fast RSI is moving away from its recent extreme (in RSI points per candle).
        With `price`, the forming candle (closed candles + one more at `price`) is included, like the live chart."""
        d = self.tfs[tf]
        m = d.last_closed(t)
        if m < lookback:
            return None
        seg = d.rsi[m - lookback + 1:m + 1]
        live = d.live_rsi(m, price) if price is not None else np.nan
        if not np.isnan(live):
            seg = np.r_[seg, live]
        if np.all(np.isnan(seg)):
            return None
        last = len(seg) - 1
        e = int(np.nanargmax(seg) if side == "short" else np.nanargmin(seg))
        if e == last:
            return dict(speed=0.0, bars=0, extreme=float(seg[e]), now=float(seg[last]))   # hasn't turned yet
        move = (seg[e] - seg[last]) if side == "short" else (seg[last] - seg[e])
        return dict(speed=float(move / (last - e)), bars=int(last - e), extreme=float(seg[e]), now=float(seg[last]))

    def check(self, t, side, price=None):
        """(allowed, reasons) for an entry at time t (ms) in direction side; price = latest 5m close."""
        sess = session_of(t)
        rng = self.range_at(t)
        factor, factor_src = self.range_factor(t)
        mult = factor if rng else 1.0
        reasons = dict(mode="RANGE" if rng else "normal", session=sess)
        if rng:
            reasons.update(range=f"{fp(rng['bot'])}-{fp(rng['top'])}", range_factor=f"{factor:.0%} ({factor_src})")
        ok = True
        for tf in self.cfg["gate_tfs"]:
            req = self.requirement(tf, t, sess)
            if req is None:
                reasons[f"{tf}_rsi"] = "still learning (not enough past reversals)"
                ok = False
                continue
            cur = self.current_speed(tf, t, side, req["lookback"], price)
            need = req["speed"] * mult
            if cur is None:
                reasons[f"{tf}_rsi"] = "no RSI data"
                ok = False
                continue
            passed = cur["speed"] >= need
            reasons[f"{tf}_rsi"] = (f"RSI {cur['extreme']:.0f}->{cur['now']:.0f}: {cur['speed']:.2f} pts/candle {'>=' if passed else '<'} needed {need:.2f} "
                                    f"(learned {req['speed']:.2f} from {req['n']} reversals, {req['session']})")
            ok = ok and passed
        return ok, reasons

    def wait_window(self, t):
        """How long a setup may wait for its RSI turn (ms): the learned lookback - how many candles reversals on the
        gating timeframe usually take (75th percentile) - so it adapts instead of being a fixed time. None while learning."""
        tf = self.cfg["gate_tfs"][0]
        req = self.requirement(tf, t, session_of(t))
        return req["lookback"] * TF_MS[tf] if req else None

    def summary(self, t, price=None):
        """For the dashboard."""
        rng = self.range_at(t)
        factor, src = self.range_factor(t)
        out = dict(range=rng, range_factor=factor, range_factor_src=src, tfs={})
        for tf in self.tfs:
            req = self.requirement(tf, t, session_of(t))
            if req:
                cur_s = self.current_speed(tf, t, "short", req["lookback"], price)
                cur_l = self.current_speed(tf, t, "long", req["lookback"], price)
                out["tfs"][tf] = dict(req, need=req["speed"] * (factor if rng else 1.0),
                                      now_short=cur_s and cur_s["speed"], now_long=cur_l and cur_l["speed"],
                                      gating=tf in self.cfg["gate_tfs"])
        return out
