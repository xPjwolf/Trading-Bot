"""
strategy_vwap.py - Bot 2: VWAP mean reversion. Shared by backtest.py and live paper trading in terminal.py.

Rules (shown for shorts; longs are the mirror image), checked when each 5-minute candle closes:
  1. VWAP = the day's volume-weighted average price, reset at 00:00 UTC, with bands at +/-2 and +/-3
     standard deviations (volume-weighted).
  2. Stretch: price reaches the +2 sigma band (this candle's high, or the previous candle closed above it).
  3. Rejection: this candle closes back inside the +2 sigma band, still at least 0.5 sigma above VWAP.
  4. RSI(14) on 5m is 70+ on this candle or the previous one.
  5. No knife-catching: skip if any of the last 3 candles touched the +3 sigma band (trend day, not a stretch).
  6. Target: 1:1 reward:risk after costs (vwap_target=True: VWAP itself, the old way). Stop: just beyond the highest high of the last 3 candles, at least 1 ATR from entry.
  7. Skip the first hour after the 00:00 UTC reset (VWAP needs data to mean something).
Account rules: 1% risk per trade including fees + slippage, at least 0.45x reward-to-risk after costs,
max 2 open trades, out after 2 hours if neither stop nor target is hit.
"""

import numpy as np

from coins import fp
import pandas as pd

import strategy as base

CONFIG = dict(
    base.CONFIG,
    band=2.0,                 # entry band (standard deviations from VWAP)
    knife_band=3.0,           # skip if this band was touched in the last `knife_lookback` candles
    knife_lookback=3,
    min_stretch=0.5,          # entry close must still be at least this many sigma away from VWAP
    warmup_bars=12,           # skip the first hour after the daily reset
    stop_lookback=3,          # stop beyond the extreme of the last 3 candles...
    stop_atr_pad=0.25,        # ...plus a quarter ATR
    default_rr=1.0,           # target = 1:1 reward:risk after fees and slippage
    vwap_target=False,        # True = target VWAP itself instead (the old way)
    min_rr=0.45,              # the trade only has to pay at least 0.45R after costs (was 1.2)
    max_hold_h=2,
    trade_hours_utc=(0, 24),  # trades around the clock
    max_open=4,               # one account trades BTC, ETH, SOL and ZEC: up to 4 trades open at once
)
SETUPS = ("VWAP",)
D = base.D


def vwap_bands(c5):
    """Daily-anchored VWAP and its volume-weighted standard deviation, per 5m candle (inclusive of that candle)."""
    tp = (c5["high"] + c5["low"] + c5["close"]) / 3
    w = c5["volume"].clip(lower=1e-9)
    day = c5["timestamp"] // D
    cw = w.groupby(day).cumsum()
    vwap = (tp * w).groupby(day).cumsum() / cw
    var = (w * tp * tp).groupby(day).cumsum() / cw - vwap * vwap
    sd = np.sqrt(var.clip(lower=0))
    n = day.groupby(day).cumcount() + 1                    # candles since the reset (this one included)
    return vwap.to_numpy(), sd.to_numpy(), n.to_numpy()


class Context:
    """Same shape as strategy.Context: build once, then evaluate(i) when 5m candle i closes."""

    def __init__(self, c5, *_, cfg=CONFIG, **__):
        self.cfg = cfg
        self.c5 = c5.reset_index(drop=True)
        self.t5 = self.c5["timestamp"].to_numpy()
        self.o, self.h, self.l, self.c = (self.c5[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        self.rsi = base.rsi(self.c)
        tr = np.maximum(self.h - self.l, np.maximum(abs(self.h - np.roll(self.c, 1)), abs(self.l - np.roll(self.c, 1))))
        tr[0] = self.h[0] - self.l[0]
        self.atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        self.vwap, self.sd, self.n = vwap_bands(self.c5)

    def target(self, c, stop, v):
        """1:1 after costs (default_rr), or VWAP itself with vwap_target on."""
        cfg = self.cfg
        if cfg.get("vwap_target", False):
            return float(v)
        cost = base.round_trip_cost(c, cfg)
        sg = 1 if stop < c else -1
        return float(c + sg * (cfg.get("default_rr", 1.0) * (abs(c - stop) + cost) + cost))

    def bands(self, i):
        k, kk = self.cfg["band"], self.cfg["knife_band"]
        v, s = self.vwap[i], self.sd[i]
        return v, s, v + k * s, v - k * s, v + kk * s, v - kk * s

    def evaluate(self, i):
        cfg = self.cfg
        if i < 2 or self.n[i] <= cfg["warmup_bars"] or not self.sd[i] > 0:
            return []
        h0 = (self.t5[i] // base.H) % 24
        lo_h, hi_h = cfg["trade_hours_utc"]
        if not lo_h <= h0 < hi_h:
            return []
        v, s, up2, dn2, up3, dn3 = self.bands(i)
        _, _, up2_prev, dn2_prev, _, _ = self.bands(i - 1)
        same_day = self.t5[i - 1] // D == self.t5[i] // D
        lb = slice(max(0, i - cfg["knife_lookback"] + 1), i + 1)
        c, t_close = self.c[i], int(self.t5[i]) + 300_000
        rsi_hi = np.nanmax([self.rsi[i], self.rsi[i - 1]])
        rsi_lo = np.nanmin([self.rsi[i], self.rsi[i - 1]])
        out = []
        far = cfg["min_stop_atr"] * float(self.atr[i])
        pad = cfg["stop_atr_pad"] * float(self.atr[i])
        sl = slice(max(0, i - cfg["stop_lookback"] + 1), i + 1)
        # ---- short: stretched above +2 sigma, closes back inside ----
        stretched_up = self.h[i] >= up2 or (same_day and self.c[i - 1] > up2_prev)
        if (stretched_up and c < up2 and c >= v + cfg["min_stretch"] * s and rsi_hi >= cfg["rsi_overbought"]
                and not (self.h[lb] >= up3).any()):
            stop = max(self.h[sl].max() + pad, c + far)
            sig = base.Signal("VWAP", "short", t_close, float(c), float(stop), self.target(float(c), float(stop), v),
                              dict(vwap=round(float(v), 1), band=f"+{cfg['band']:g}σ {fp(up2)}", rsi=round(float(rsi_hi), 1),
                                   stretch=f"{(c - v) / s:.1f}σ"))
            if base.net_rr(sig.entry, sig.stop, sig.target, cfg) >= cfg["min_rr"]:
                out.append(sig)
        # ---- long: stretched below -2 sigma, closes back inside ----
        stretched_dn = self.l[i] <= dn2 or (same_day and self.c[i - 1] < dn2_prev)
        if (stretched_dn and c > dn2 and c <= v - cfg["min_stretch"] * s and rsi_lo <= cfg["rsi_oversold"]
                and not (self.l[lb] <= dn3).any()):
            stop = min(self.l[sl].min() - pad, c - far)
            sig = base.Signal("VWAP", "long", t_close, float(c), float(stop), self.target(float(c), float(stop), v),
                              dict(vwap=round(float(v), 1), band=f"-{cfg['band']:g}σ {fp(dn2)}", rsi=round(float(rsi_lo), 1),
                                   stretch=f"{(v - c) / s:.1f}σ"))
            if base.net_rr(sig.entry, sig.stop, sig.target, cfg) >= cfg["min_rr"]:
                out.append(sig)
        return out

    # ---------- live checklist ----------
    def diagnose(self, i):
        """Every entry condition for candle i, as Bot 2 judged it. ready == evaluate(i) produces that side."""
        cfg, chk = self.cfg, base._chk
        t0 = int(self.t5[i])
        common = [chk("VWAP has an hour of data today", i >= 2 and self.n[i] > cfg["warmup_bars"],
                      f"{int(self.n[i]) * 5} min since the 00:00 UTC reset (needs > {cfg['warmup_bars'] * 5})"),
                  chk("Price is moving (bands have width)", bool(self.sd[i] > 0), f"1σ = ${fp(self.sd[i])}")]
        lo_h, hi_h = cfg["trade_hours_utc"]
        if (lo_h, hi_h) != (0, 24):
            h0 = (t0 // base.H) % 24
            common.append(chk(f"Trading hours ({lo_h:02d}-{hi_h:02d} UTC)", lo_h <= h0 < hi_h, f"{h0:02d}:00 UTC"))
        cards = []
        if i < 2 or not self.sd[i] > 0:
            for side in ("short", "long"):
                cards.append(dict(setup="VWAP", side=side, title=f"VWAP reversion ({side})", ready=False,
                                  checks=common + [chk("Rest of the rules", None, "need VWAP bands first")]))
            return cards
        v, s, up2, dn2, up3, dn3 = self.bands(i)
        _, _, up2_prev, dn2_prev, _, _ = self.bands(i - 1)
        same_day = self.t5[i - 1] // D == self.t5[i] // D
        lb = slice(max(0, i - cfg["knife_lookback"] + 1), i + 1)
        sl = slice(max(0, i - cfg["stop_lookback"] + 1), i + 1)
        c, h, l = self.c[i], self.h[i], self.l[i]
        far, pad = cfg["min_stop_atr"] * float(self.atr[i]), cfg["stop_atr_pad"] * float(self.atr[i])
        k, kk, ms = cfg["band"], cfg["knife_band"], cfg["min_stretch"]
        for side in ("short", "long"):
            short = side == "short"
            checks = list(common)
            if short:
                stretched = h >= up2 or (same_day and self.c[i - 1] > up2_prev)
                checks.append(chk(f"Stretched to +{k:g}σ ({fp(up2)})", stretched, f"high {fp(h)}, previous close {fp(self.c[i - 1])}"))
                checks.append(chk(f"Closed back inside +{k:g}σ", c < up2, f"close {fp(c)}"))
                checks.append(chk(f"Still >= {ms:g}σ above VWAP {fp(v)}", c >= v + ms * s, f"{(c - v) / s:+.1f}σ"))
                rv = np.nanmax([self.rsi[i], self.rsi[i - 1]])
                checks.append(chk(f"RSI(14) 5m >= {cfg['rsi_overbought']:.0f} (this or last candle)", rv >= cfg["rsi_overbought"], f"{rv:.1f}" if rv == rv else "not enough data"))
                knife = bool((self.h[lb] >= up3).any())
                checks.append(chk(f"No +{kk:g}σ touch in the last {cfg['knife_lookback']} candles (not a trend day)", not knife,
                                  f"+{kk:g}σ at {fp(up3)}, highest high {fp(self.h[lb].max())}"))
                stop = max(self.h[sl].max() + pad, c + far)
            else:
                stretched = l <= dn2 or (same_day and self.c[i - 1] < dn2_prev)
                checks.append(chk(f"Stretched to -{k:g}σ ({fp(dn2)})", stretched, f"low {fp(l)}, previous close {fp(self.c[i - 1])}"))
                checks.append(chk(f"Closed back inside -{k:g}σ", c > dn2, f"close {fp(c)}"))
                checks.append(chk(f"Still >= {ms:g}σ below VWAP {fp(v)}", c <= v - ms * s, f"{(c - v) / s:+.1f}σ"))
                rv = np.nanmin([self.rsi[i], self.rsi[i - 1]])
                checks.append(chk(f"RSI(14) 5m <= {cfg['rsi_oversold']:.0f} (this or last candle)", rv <= cfg["rsi_oversold"], f"{rv:.1f}" if rv == rv else "not enough data"))
                knife = bool((self.l[lb] <= dn3).any())
                checks.append(chk(f"No -{kk:g}σ touch in the last {cfg['knife_lookback']} candles (not a trend day)", not knife,
                                  f"-{kk:g}σ at {fp(dn3)}, lowest low {fp(self.l[lb].min())}"))
                stop = min(self.l[sl].min() - pad, c - far)
            tgt = self.target(float(c), float(stop), v)
            what = "VWAP" if cfg.get("vwap_target", False) else "1:1"
            rr = base.net_rr(float(c), float(stop), tgt, cfg)
            checks.append(chk(f"Reward:risk >= {cfg['min_rr']} after costs (target = {what})", rr >= cfg["min_rr"],
                              f"{rr:.2f} - stop {fp(stop)}, target {fp(tgt)}"))
            cards.append(dict(setup="VWAP", side=side, title=f"VWAP reversion ({side})", checks=checks,
                              ready=all(x["ok"] is True for x in checks)))
        return cards
