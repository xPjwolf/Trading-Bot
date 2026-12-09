"""
project.py - "Project": your personal strategy (replaces Bot 1 + Bot 3).

HOW IT FINDS TRADES
  1. REACTION (arms a "watch" - the bot starts looking for an entry)
     - price trades up into a 15m-or-higher HIGH, or down into a 15m-or-higher LOW:
         confirmed swing highs/lows on 15m (last 2 days), 1h (last 5 days), 4h (last 10 days),
         and the highs/lows of finished Asia / London / New York sessions and the previous day.
       "Into" = within half a 15m candle range (0.5 x 15m ATR) of the level, without a 5m close beyond it.
     - or price returns into a 15m-or-higher IMBALANCE: a 15m or 1h candle that moved hard in one direction
       (body >= 1.2 x that timeframe's ATR, and mostly body) - its body is the zone - plus 15m fair value gaps.
       No perfect gap needed. A bullish imbalance is support (looks for longs), a bearish one resistance (shorts).
     No literal sweep is required.

  2. REVERSAL ENTRY - on a 5m candle close, while a watch is live:
       5m candle closes in the reversal direction (bearish and back below a high / bullish and back above a low)
     + 15m RSI turning at least as fast as learned (rsi_timing.py - incl. range mode)
     + futures delta on that 5m candle agrees (negative for shorts, positive for longs)
     + reward:risk >= 0.45 after costs (stop beyond the reaction's extreme; target the nearest 1h-or-higher swing or
       session level on the other side, at most 2R) - NOW: target = exactly 1:1 after costs (default_rr; copies can
       set target_band to accept a level within that many R of 1:1)
     A watch ends if price CLOSES beyond the level/zone, or after the learned waiting time (how many 15m candles
     reversals usually take), or once it has produced an entry.

  3. CONTINUATION - when a reaction goes AGAINST the higher-timeframe trend (a high in an uptrend, a low in a
     downtrend), a continuation watch starts alongside it. If no reversal entry happens and price corrects
     (moves at least 1 x the 1h ATR away from the reaction's extreme), the bot looks for an entry WITH the trend:
       trend still the same + 5m candle closes in the trend direction + learned RSI turn + delta agrees
     + reward:risk >= 0.45 (stop beyond the correction's extreme, target back at the reaction's extreme, max 2R) - NOW: exactly 1:1 after costs.
     It's cancelled if the reversal entry was taken, if price closes beyond the reaction level before correcting,
     if price makes a new extreme after the correction, or after 12 hours.

  One trade per direction per candle (continuation preferred over a reversal in the same direction). After an
  entry, the other watches in that direction are cleared - they describe the same move.

  Trend = the same 4h/1h definition the terminal has always used. No order-book walls, funding or trading-hour
  filters - RSI and delta are the deciding factors, as you asked. All of it uses only candles that had closed.
"""

import copy

import numpy as np

from coins import fp

import strategy as base
from rsi_timing import wilder_atr

H, D, M5, M15 = base.H, base.D, 300_000, 900_000

CONFIG = dict(
    base.CONFIG,
    trade_hours_utc=(0, 24),
    level_near_atr=0.5,          # "near a level" = within 0.5 x 15m ATR
    swing_spans_h={"15m": 48, "1h": 120, "4h": 240},
    rearm_min=60,                # the same level/zone doesn't start a new watch within an hour of the last one
    imb_body_atr=1.2,            # imbalance candle: body >= 1.2 x ATR of its timeframe...
    imb_body_frac=0.6,           # ...and body >= 60% of the candle's range
    imb_max_age_h=48,
    imb_min_gap_candles=2,       # price must have left the zone for 2 x 15m before a return counts
    use_fvg_zones=True,
    rev_wait_fallback_min=60,    # waiting time while the RSI timing is still learning
    cont_pullback_atr1h=1.0,     # continuation: correction of at least 1 x 1h ATR
    cont_max_h=12,
    catchup_max=288,             # live: replay up to 24h of 5m candles to catch reactions after a restart/gap
    stop_buffer_pct=0.0111,      # stop this % beyond the reaction's extreme ($10 on BTC at $90k)
    target_buffer_pct=0.0111,    # target this % in front of the level
    max_open=4,                  # one account trades BTC, ETH, SOL and ZEC: up to 4 trades open at once
    default_rr=1.0,              # the target: 1:1 reward:risk after fees and slippage (was the nearest 1h+ level, max 2R)
    target_at_levels=False,      # True = stop short of a nearer 1h+ level / the reaction's extreme instead (the old way)
    target_band=0.0,             # 0 = always exactly 1:1 (Project). Smart Exits uses 0.2: aim for 1:1, but if a 1h+ level
                                 # gives 0.8-1.2R (after costs), target that level instead (the closest to 1:1)
    min_rr=0.45,                 # reward:risk isn't a reason to enter: the target is the level the setup aims for, and
                                 # the trade only has to pay at least 0.45R after fees and slippage (was 1.5)
)
SETUPS = ("REVERSAL", "CONTINUATION")
USES_MEMORY = True               # the terminal keeps Project's watches between candles
CHECKLIST_HAS_GATE = True        # its checklist already includes the RSI-timing requirement

_chk = base._chk


def one_to_one(c, stop, side, cfg):
    """The target that pays default_rr (1:1) after fees and slippage, for entry c and this stop."""
    cost = base.round_trip_cost(c, cfg)
    sg = 1 if side == "long" else -1
    return float(c + sg * (cfg["default_rr"] * (abs(c - stop) + cost) + cost))


def band_target(c, stop, side, cands, cfg, tbuf=0.0):
    """(target, name or None): 1:1 after costs (default_rr), unless one of the candidate levels [(price, name)] -
    placed tbuf in front of the level - gives a reward:risk within default_rr +- target_band; then the one closest to
    1:1. name is None when the plain 1:1 target is used."""
    cost = base.round_trip_cost(c, cfg)
    sg = 1 if side == "long" else -1
    one = one_to_one(c, stop, side, cfg)
    band = cfg.get("target_band", 0.0)
    if band <= 0:
        return one, None
    best = None
    for p, nm in cands:
        tp = p - sg * tbuf
        if (tp - c) * sg <= 0:
            continue
        rr = base.net_rr(c, stop, tp, cfg)
        if abs(rr - cfg["default_rr"]) <= band + 1e-12 and (best is None or abs(rr - cfg["default_rr"]) < best[0]):
            best = (abs(rr - cfg["default_rr"]), tp, nm)
    return (best[1], best[2]) if best else (one, None)


class Context(base.Context):
    def __init__(self, c5, c15, c1h, c4h, delta=None, funding=None, book_at=None, use_delta=True, cfg=CONFIG,
                 timing=None, armed=None, coin="BTC", **_ignored):
        super().__init__(c5, c15, c1h, c4h, delta=delta, funding=funding, book_at=None, use_walls=False,
                         use_delta=use_delta, use_funding=False, cfg=cfg, timing=timing, coin=coin)
        self._indicators()
        self._start(armed)
        self._memo = {}
        self._extra()

    @classmethod
    def from_shared(cls, shared, cfg=None, armed=None):
        """A Context for one bot that reuses the candles + indicators another Context already worked out.
        Project and its four copies judge the same coin on the same 5m candle with the same data, so the heavy
        part (swings, ATRs, imbalance zones, FVGs, RSI) is built once and shared. What is per bot stays per bot:
        its settings, its watches (memory), its checklist, and any extra rule the copy adds (_extra)."""
        obj = cls.__new__(cls)
        obj.__dict__.update(shared.__dict__)              # shallow: the arrays are shared and only ever read
        if cfg is not None:
            obj.cfg = cfg
        obj._start(armed)
        obj._memo = shared._memo                          # results that depend only on the data (trend, RSI gate)
        obj._extra()
        return obj

    def _start(self, armed):
        """Per-bot state: the watches this bot keeps between candles, and its last checklist."""
        self.armed, self.blocked = [], []
        self.mem = armed if isinstance(armed, dict) else {}
        self.mem.setdefault("watches", [])
        self.mem.setdefault("recent", [])                 # (side, ref, armed_t) - stops re-arming the same spot
        self.mem.setdefault("last_t", None)
        self.mem.setdefault("seq", 0)
        self.cards, self._cards_i = None, None

    def _extra(self):
        """Copies of Project (project_clones.py) add their own pieces here."""

    def _indicators(self):
        cfg = self.cfg
        k = cfg["swing_lookback"]
        self.sw4h_hi, self.sw4h_lo = base.swings(self.c4h, k)
        self._swt["4hh"] = np.array([x[0] for x in self.sw4h_hi], dtype=np.int64)
        self._swt["4hl"] = np.array([x[0] for x in self.sw4h_lo], dtype=np.int64)
        self.t15 = self.c15["timestamp"].to_numpy(dtype=np.int64)
        self.t1h = self.c1h["timestamp"].to_numpy(dtype=np.int64)
        self.atr15 = wilder_atr(*(self.c15[x].to_numpy(dtype=float) for x in ("high", "low", "close"))) if len(self.c15) else np.array([])
        self.atr1h = wilder_atr(*(self.c1h[x].to_numpy(dtype=float) for x in ("high", "low", "close"))) if len(self.c1h) else np.array([])
        self.zones = self._find_zones()
        self._zone_t = np.array([z[0] for z in self.zones], dtype=np.int64)

    # ---------- building blocks ----------
    def sbuf(self, price):
        """Stop buffer beyond the extreme, as a % of price ($10 on BTC at $90k - the same size on every coin)."""
        return price * self.cfg["stop_buffer_pct"] / 100

    def tbuf(self, price):
        return price * self.cfg["target_buffer_pct"] / 100

    def _atr_at(self, t, ts, atr, ms):
        n = int(np.searchsorted(ts + ms, t, side="right")) - 1
        return float(atr[n]) if n >= 0 else float(self.atr[max(0, int(np.searchsorted(self.t5, t)) - 1)]) * 2

    def atr15_at(self, t):
        return self._atr_at(t, self.t15, self.atr15, M15)

    def atr1h_at(self, t):
        return self._atr_at(t, self.t1h, self.atr1h, H)

    def _find_zones(self):
        """Imbalance zones: (usable_from_ms, side, bottom, top, label). side long = support, short = resistance."""
        cfg, out = self.cfg, []
        for df, atr, ms, name in ((self.c15, self.atr15, M15, "15m"), (self.c1h, self.atr1h, H, "1h")):
            if len(df) < 20:
                continue
            o, h, l, c, ts = (df[x].to_numpy(dtype=float) for x in ("open", "high", "low", "close", "timestamp"))
            for j in range(15, len(df)):
                body, rng = abs(c[j] - o[j]), h[j] - l[j]
                if rng > 0 and body >= cfg["imb_body_atr"] * atr[j - 1] and body >= cfg["imb_body_frac"] * rng:
                    side = "long" if c[j] > o[j] else "short"
                    out.append((int(ts[j]) + ms, side, float(min(o[j], c[j])), float(max(o[j], c[j])), f"{name} imbalance"))
        if cfg["use_fvg_zones"]:
            out += [(f, s, b, t, "15m fair value gap") for f, s, b, t in self.fvgs]
        out.sort(key=lambda z: z[0])
        return out

    def levels_at(self, j):
        """Fresh 15m+ highs and lows as of candle j: ([(price, label)], [(price, label)])."""
        cfg, t = self.cfg, int(self.t5[j])
        sp = cfg["swing_spans_h"]
        highs = [(p, "15m swing high") for p in self._recent("15h", self.sw15_hi, t, sp["15m"] * H)] + \
                [(p, "1h swing high") for p in self._recent("1hh", self.sw1h_hi, t, sp["1h"] * H)] + \
                [(p, "4h swing high") for p in self._recent("4hh", self.sw4h_hi, t, sp["4h"] * H)]
        lows = [(p, "15m swing low") for p in self._recent("15l", self.sw15_lo, t, sp["15m"] * H)] + \
               [(p, "1h swing low") for p in self._recent("1hl", self.sw1h_lo, t, sp["1h"] * H)] + \
               [(p, "4h swing low") for p in self._recent("4hl", self.sw4h_lo, t, sp["4h"] * H)]
        for name, hh, ll in self.session_levels(j, completed_only=True):
            highs.append((hh, f"{name} high"))
            lows.append((ll, f"{name} low"))
        lb = slice(max(0, j - cfg["sweep_fresh_bars"]), j)
        if lb.stop > lb.start:                            # broken levels (closed beyond in the last hour) don't count
            mx, mn = self.c[lb].max(), self.c[lb].min()
            highs = [x for x in highs if mx < x[0]]
            lows = [x for x in lows if mn > x[0]]
        return highs, lows

    # ---------- watches ----------
    def _new_id(self):
        self.mem["seq"] += 1
        return self.mem["seq"]

    def _recently_armed(self, side, ref, t, near):
        return any(s == side and abs(r - ref) <= near and t - at < self.cfg["rearm_min"] * 60_000 for s, r, at in self.mem["recent"])

    def _arm(self, j):
        """Start watches for reactions on candle j."""
        cfg, mem = self.cfg, self.mem
        t0 = int(self.t5[j])
        t_close = t0 + M5
        h, l, c = self.h[j], self.l[j], self.c[j]
        near = cfg["level_near_atr"] * self.atr15_at(t_close)
        highs, lows = self.levels_at(j)
        found = []
        hit = [x for x in highs if h >= x[0] - near and c <= x[0] + near]
        if hit:
            top = max(p for p, _ in hit)
            grp = sorted({lb for p, lb in hit if p >= top - near})
            found.append(("short", top, None, f"{' + '.join(grp)} {fp(top)}", top + near))
        hit = [x for x in lows if l <= x[0] + near and c >= x[0] - near]
        if hit:
            bot = min(p for p, _ in hit)
            grp = sorted({lb for p, lb in hit if p <= bot + near})
            found.append(("long", bot, None, f"{' + '.join(grp)} {fp(bot)}", bot - near))
        a = np.searchsorted(self._zone_t, t0 - cfg["imb_max_age_h"] * H)
        b = np.searchsorted(self._zone_t, t0 - cfg["imb_min_gap_candles"] * M15, side="right")
        for used_from, side, zb, zt, label in self.zones[a:b]:
            k0 = int(np.searchsorted(self.t5, used_from))
            if k0 >= j or j < 1:
                continue
            if side == "short":                            # resistance: price comes up into it from below
                if not (h >= zb and c <= zt and self.h[j - 1] < zb) or self.c[k0:j].max() > zt:
                    continue
                found.append(("short", zt, (zb, zt), f"{label} {fp(zb)}-{fp(zt)}", zt + near))
            else:
                if not (l <= zt and c >= zb and self.l[j - 1] > zt) or self.c[k0:j].min() < zb:
                    continue
                found.append(("long", zb, (zb, zt), f"{label} {fp(zb)}-{fp(zt)}", zb - near))
        win = self.timing.wait_window(t_close) if self.timing is not None else None
        win = win or cfg["rev_wait_fallback_min"] * 60_000
        for side, ref, zone, origin, invalid in found:
            live = [w for w in mem["watches"] if w["kind"] == "REVERSAL" and w["side"] == side and abs(w["ref"] - ref) <= near]
            if live or self._recently_armed(side, ref, t_close, near):
                continue
            ext = float(h) if side == "short" else float(l)
            wid = self._new_id()
            mem["watches"].append(dict(id=wid, kind="REVERSAL", side=side, origin=origin, ref=float(ref), zone=zone,
                                       armed_t=t_close, until=t_close + win, extreme=ext, extreme_t=t0,
                                       invalid=float(invalid)))
            mem["recent"].append((side, float(ref), t_close))
            tr = self.trend(t0)
            if (side == "short" and tr > 0) or (side == "long" and tr < 0):
                mem["watches"].append(dict(id=self._new_id(), kind="CONTINUATION", side="long" if side == "short" else "short",
                                           origin=f"correction after reacting at {origin}", parent=wid, ref=float(ref),
                                           invalid=float(invalid), armed_t=t_close, until=t_close + cfg["cont_max_h"] * H,
                                           peak=ext, active=False, corr=None, corr_t=None, activated_t=None))
        mem["recent"] = [x for x in mem["recent"] if t_close - x[2] < cfg["rearm_min"] * 60_000]

    def _update(self, j):
        """Move every watch forward by candle j: extremes, expiry, invalidation, continuation activation."""
        t0 = int(self.t5[j])
        t_close = t0 + M5
        h, l, c = self.h[j], self.l[j], self.c[j]
        keep = []
        for w in self.mem["watches"]:
            if w["armed_t"] >= t_close:                   # armed on this very candle - nothing to update yet
                keep.append(w)
                continue
            if t_close > w["until"]:
                continue
            short_rev = (w["kind"] == "REVERSAL") == (w["side"] == "short")   # reaction was at a high
            if w["kind"] == "REVERSAL":
                if (c > w["invalid"]) if w["side"] == "short" else (c < w["invalid"]):
                    continue                              # closed beyond the level/zone - reaction failed
                new = float(h) if w["side"] == "short" else float(l)
                if (new > w["extreme"]) if w["side"] == "short" else (new < w["extreme"]):
                    w["extreme"], w["extreme_t"] = new, t0    # when the extreme happened (5m candle start)
            else:
                if not w["active"]:
                    if (c > w["invalid"]) if short_rev else (c < w["invalid"]):
                        continue                          # trend just carried on through the level - no correction
                    w["peak"] = max(w["peak"], float(h)) if short_rev else min(w["peak"], float(l))
                    far = self.cfg["cont_pullback_atr1h"] * self.atr1h_at(t_close)
                    if ((w["peak"] - l) if short_rev else (h - w["peak"])) >= far:
                        w["active"], w["corr"], w["activated_t"] = True, float(l) if short_rev else float(h), t_close
                        w["corr_t"] = t0
                else:
                    if (c > w["peak"]) if short_rev else (c < w["peak"]):
                        continue                          # new extreme after the correction - moved on without us
                    new = float(l) if short_rev else float(h)
                    if (new < w["corr"]) if short_rev else (new > w["corr"]):
                        w["corr"], w["corr_t"] = new, t0
            keep.append(w)
        self.mem["watches"] = keep

    # ---------- entries + checklist (one pass, so they always agree) ----------
    def _target(self, i, side, c, stop):
        """1:1 after costs (default_rr). With target_at_levels on: the nearest 1h-or-higher swing / session level on the
        other side if that's closer. 15m swings are left out as targets: there's nearly always a small one just beyond
        price, which would make every reversal fail reward:risk."""
        cfg = self.cfg
        cost = base.round_trip_cost(c, cfg)
        highs, lows = self.levels_at(i)
        highs = [x for x in highs if not x[1].startswith("15m")]
        lows = [x for x in lows if not x[1].startswith("15m")]
        if not cfg.get("target_at_levels", True):     # 1:1, or a 1h+ level that lands within the band around it
            return band_target(c, stop, side, lows if side == "short" else highs, cfg, self.tbuf(c))[0]
        if side == "short":
            dflt = c - cfg["default_rr"] * (stop - c + cost) - cost
            opp = [p for p, _ in lows if p < c]
            return max([dflt] + [p + self.tbuf(c) for p in opp])
        dflt = c + cfg["default_rr"] * (c - stop + cost) + cost
        opp = [p for p, _ in highs if p > c]
        return min([dflt] + [p - self.tbuf(c) for p in opp])

    def _judge(self, i, w):
        """Checklist for one watch on candle i + the signal if everything passes."""
        cfg = self.cfg
        t0 = int(self.t5[i])
        t_close = t0 + M5
        o, h, l, c = self.o[i], self.h[i], self.l[i], self.c[i]
        side, short = w["side"], w["side"] == "short"
        checks = []
        if w["kind"] == "REVERSAL":
            checks.append(_chk(f"Reaction at a 15m+ {'high / bearish imbalance' if short else 'low / bullish imbalance'}", True,
                               f"{w['origin']} - looking until {base.time_utc(w['until'])} UTC"))
            ok = (c < o and c < w["ref"]) if short else (c > o and c > w["ref"])
            checks.append(_chk(f"5m candle closed {'bearish, back below' if short else 'bullish, back above'} the level", ok,
                               f"open {fp(o)} -> close {fp(c)} vs {fp(w['ref'])}"))
        else:
            tr = self.trend(t0)
            want = 1 if side == "long" else -1
            checks.append(_chk(f"Higher-timeframe trend still {'up' if want > 0 else 'down'}", tr == want,
                               {1: "UP", -1: "DOWN", 0: "unclear"}[tr] + f" - watching since {w['origin']}"))
            far = cfg["cont_pullback_atr1h"] * self.atr1h_at(t_close)
            moved = (w["peak"] - min(w["corr"] if w["active"] else l, l)) if side == "long" else (max(w["corr"] if w["active"] else h, h) - w["peak"])
            checks.append(_chk(f"Correction of >= {cfg['cont_pullback_atr1h']:g} x 1h ATR off the {'high' if side == 'long' else 'low'}",
                               w["active"], f"${fp(moved)} of ${fp(far)} from {fp(w['peak'])}"))
            ok = c > o if side == "long" else c < o
            checks.append(_chk(f"5m candle closed {'bullish' if side == 'long' else 'bearish'} (back with the trend)", ok,
                               f"open {fp(o)} -> close {fp(c)}"))
        if self.timing is not None:
            key = ("gate", t_close, side, float(c))
            if key not in self._memo:
                self._memo[key] = self.timing.check(t_close, side, price=float(c))
            gok, why = self._memo[key]
            checks.append(_chk("15m RSI turning at least as fast as learned", gok,
                               f"{why.get('15m_rsi', '')} · {why.get('mode', '')} mode"))
        else:
            why = {}
        d = self.delta.get(t0)
        if self.use_delta:
            checks.append(_chk(f"Futures delta {'negative' if short else 'positive'} on this candle",
                               d is not None and (d < 0 if short else d > 0), "no data" if d is None else f"{d:+.1f} {self.coin}"))
        if w["kind"] == "REVERSAL":
            ext = max(w["extreme"], h) if short else min(w["extreme"], l)
        else:
            ext = (min(w["corr"], l) if w["active"] else l) if side == "long" else (max(w["corr"], h) if w["active"] else h)
        stop = self.widen(i, c, ext + self.sbuf(c) if short else ext - self.sbuf(c), side)
        if w["kind"] == "REVERSAL":
            target = self._target(i, side, c, stop)
        else:
            cost = base.round_trip_cost(c, cfg)
            back = w["peak"] - self.tbuf(c) if side == "long" else w["peak"] + self.tbuf(c)
            dflt = c + cfg["default_rr"] * (c - stop + cost) + cost if side == "long" else c - cfg["default_rr"] * (stop - c + cost) - cost
            if not cfg.get("target_at_levels", True):     # 1:1, or back at the reaction's extreme if that's in the band
                target = band_target(c, stop, side, [(w["peak"], "reaction extreme")], cfg, self.tbuf(c))[0]
            else:
                target = min(back, dflt) if side == "long" else max(back, dflt)
        rr = base.net_rr(float(c), float(stop), float(target), cfg)
        good = (stop > c and target < c) if short else (stop < c and target > c)
        checks.append(_chk(f"Reward:risk >= {cfg['min_rr']} after costs", good and rr >= cfg["min_rr"],
                           f"{rr:.2f} - stop {fp(stop)}, target {fp(target)}"))
        ready = all(x["ok"] is True for x in checks)
        sig = None
        if ready:
            reasons = dict(kind=w["kind"].lower(), origin=w["origin"], **{k: v for k, v in why.items() if k in ("mode", "15m_rsi", "range", "range_factor")})
            if d is not None:
                reasons["delta"] = round(d, 1)
            reasons["waited"] = f"{(t_close - w['armed_t']) // 60_000} min"
            if w["kind"] == "CONTINUATION":
                reasons["correction"] = f"from {fp(w['peak'])} to {fp(w['corr'])}"
            sig = base.Signal(w["kind"], side, t_close, float(c), float(stop), float(target), reasons)
        return checks, ready, sig

    def trend(self, t):
        key = ("trend", t)
        if key not in self._memo:
            self._memo[key] = super().trend(t)
        return self._memo[key]

    def evaluate(self, i, commit=True):
        if len(self._memo) > 5000:
            self._memo.clear()
        mem = self.mem if commit else copy.deepcopy(self.mem)
        real = self.mem
        self.mem = mem
        try:
            t_i = int(self.t5[i])
            last = mem["last_t"]
            if last is None or last > t_i:
                start = max(1, i - 12)                    # fresh start: catch reactions from the last hour
            elif last == t_i:
                start = i + 1                             # this candle was already processed - just judge it again
            else:
                start = max(1, int(np.searchsorted(self.t5, last, side="right")), i - self.cfg["catchup_max"])
            for j in range(start, i + 1):
                self._update(j)
                self._arm(j)
            mem["last_t"] = t_i
            judged = [(w, *self._judge(i, w)) for w in mem["watches"]]
            # one trade per direction per candle: with-trend continuation first, then the newest reaction
            out, sides = [], set()
            for w, checks, ready, sig in sorted(judged, key=lambda x: (x[0]["kind"] != "CONTINUATION", -x[0]["armed_t"])):
                if ready and w["side"] not in sides:
                    sides.add(w["side"])
                    out.append(sig)
            # after an entry, that direction's other watches describe the same move - clear them; a taken reversal
            # also cancels its continuation watch (that one points the other way)
            parents = {w["id"] for w in mem["watches"] if w["kind"] == "REVERSAL" and w["side"] in sides}
            mem["watches"] = [w for w in mem["watches"] if w["side"] not in sides and w.get("parent") not in parents]
            self.cards, self._cards_i = self._make_cards(i, judged, out), i
            return out
        finally:
            self.mem = real

    def _make_cards(self, i, judged, out):
        cards = []
        c = self.c[i]
        t0 = int(self.t5[i])
        for kind, side, title in (("REVERSAL", "short", "Reversal short (at a high)"), ("REVERSAL", "long", "Reversal long (at a low)"),
                                  ("CONTINUATION", "long", "Continuation long (uptrend correction)"),
                                  ("CONTINUATION", "short", "Continuation short (downtrend correction)")):
            mine = [(w, ch, rd) for w, ch, rd, _ in judged if w["kind"] == kind and w["side"] == side]
            fired = any(s.setup == kind and s.side == side for s in out)
            if mine and not fired and any(rd for _, _, rd in mine):
                # its rules passed, but the other setup took this direction's trade on this candle
                w, ch, rd = max(mine, key=lambda x: x[0]["armed_t"])
                cards.append(dict(setup=kind, side=side, title=title, checks=ch, ready=False,
                                  note=f"all rules met, but the {'continuation' if kind == 'REVERSAL' else 'reversal'} "
                                       f"took the {side} trade on this candle (one trade per direction)"))
                continue
            if mine:
                w, ch, rd = max(mine, key=lambda x: (x[2], sum(y["ok"] is True for y in x[1]), x[0]["armed_t"]))
                note = f"{len(mine)} watches live" if len(mine) > 1 else None
                cards.append(dict(setup=kind, side=side, title=title, checks=ch, ready=fired, note=note))
                continue
            if kind == "REVERSAL":
                highs, lows = self.levels_at(i)
                cand = [p for p, _ in highs if p > c] if side == "short" else [p for p, _ in lows if p < c]
                if cand:
                    p = min(cand) if side == "short" else max(cand)
                    det = f"nearest {'high' if side == 'short' else 'low'} {fp(p)} ({'+' if side == 'short' else '-'}${fp(abs(p - c))} away)"
                else:
                    det = f"no fresh 15m+ {'high above' if side == 'short' else 'low below'} price"
                checks = [_chk(f"Reaction at a 15m+ {'high / bearish imbalance' if side == 'short' else 'low / bullish imbalance'}",
                               False, det)]
                rest = ["5m candle closes in the reversal direction", "15m RSI turning at least as fast as learned"] + \
                       (["Futures delta agrees"] if self.use_delta else []) + [f"Reward:risk >= {self.cfg['min_rr']} after costs"]
            else:
                tr = self.trend(t0)
                want = 1 if side == "long" else -1
                checks = [_chk(f"Higher-timeframe trend {'up' if want > 0 else 'down'}", tr == want, {1: "UP", -1: "DOWN", 0: "unclear"}[tr]),
                          _chk(f"Counter-trend reaction at a {'high' if side == 'long' else 'low'} to continue from", False,
                               "none live - starts when price reacts against the trend")]
                rest = ["Correction of >= 1 x 1h ATR", "5m candle closes with the trend", "15m RSI turning at least as fast as learned"] + \
                       (["Futures delta agrees"] if self.use_delta else []) + [f"Reward:risk >= {self.cfg['min_rr']} after costs"]
            checks += [_chk(n, None, "checked once a watch is live") for n in rest]
            cards.append(dict(setup=kind, side=side, title=title, checks=checks, ready=False))
        return cards

    def diagnose(self, i):
        if self._cards_i == i and self.cards is not None:
            return self.cards
        self.evaluate(i, commit=False)
        return self.cards


def waiting_summary(mem):
    """What the terminal shows under 'looking for an entry'."""
    out = []
    for w in (mem or {}).get("watches", []):
        out.append(dict(kind=w["kind"], side=w["side"], origin=w["origin"], since=w["armed_t"], until=w["until"],
                        active=w.get("active", True)))
    return out
