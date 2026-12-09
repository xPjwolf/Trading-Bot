"""
project_clones.py - test copies of Project, for the "which extra rule helps?" experiment (plus the Learned Filter, b8).

Project itself (project.py) is the CONTROL GROUP and is not changed. Each copy below enters with Project's exact
rules and adds ONE extra rule. Each copy has its own $10,000 paper account and its own journal page, so the five
results can be compared side by side.

  Project + Smart Exits      same entries. While in a trade, after every 5m close, it re-scores the move from
                             15m RSI, 1h/4h candle closes and futures delta, and moves the stop and target:
                             strong move -> push the target to the next liquidity level and trail the stop;
                             weak move   -> pull the target in to the nearest level, tighten the stop;
                             invalid     -> close the trade early.
  Project + Breakeven        same entries. Once the trade is BE_TRIGGER_R in profit (after costs), the stop moves
                             to breakeven (the price where a stop-out costs ~$0 after fees and slippage).
  Project + Trendlines       Project's entry rules PLUS: a 1h or 4h trendline must back the trade - either a bounce
                             off it (respect) or a fresh 1h/4h close through it (breakout). Stop and target come from
                             the lines: stop just beyond the line it bounced off / broke through (or the reaction's
                             extreme if that went further), target in front of the next trendline ahead (e.g. a short
                             off falling resistance targets the support line below). No fixed reward:risk - it only
                             has to pay at least tl_min_rr (0.45R) after costs.
  Project + Floors/Ceilings  Project's entry rules PLUS: the reaction must happen at a higher-timeframe floor or
                             ceiling (4h / daily swing levels, grouped when they line up). Then it scales down and
                             enters on the 5m like Project. Stop beyond that floor/ceiling (or the reaction's extreme),
                             target in front of the next floor/ceiling on the other side (short off a ceiling -> the
                             floor below). No fixed reward:risk - at least fc_min_rr (0.45R) after costs.
  Project + AMD              Project finds the trade, but this copy doesn't enter yet. AMD = Accumulation,
                             Manipulation, Distribution ("power of three"): price ranges (accumulation), then a quick
                             push the WRONG way takes out the stops beyond the range (manipulation, a stop hunt), then
                             the real move starts (distribution). So it waits for that stop hunt below the range (above
                             it for shorts), checks Project's trade is still good (target not reached, RSI turn,
                             delta, reward:risk with the stop beyond the hunt), and enters when price turns back and
                             breaks the last 3 candles' highs (lows for shorts). If price just keeps going through the
                             range (3 closes beyond it, or too deep), that was a real breakdown, not a hunt: the setup
                             is dropped. If a trade is stopped out, it watches whether
                             the stop-out was another hunt (price closes back inside within 3 candles) and re-enters
                             once if the trade is still good; if not, it avoids that direction.

Every adjustable number is in the TUNING blocks below (one per bot), with a plain note on each.
Stops managed by these bots only ever TIGHTEN (never widen), so a loss is never bigger than the planned 1R and R
stays comparable with Project. R is always measured against the risk at entry.
"""

import copy
import types

import numpy as np
import pandas as pd

import project as P
import strategy as base
from coins import fp
from rsi_timing import wilder_atr

H, D, M5, M15 = base.H, base.D, 300_000, 900_000
_chk = base._chk

# =====================================================================================================================
# TUNING - change numbers here. (Defaults picked where your rules left room; see the notes.)
# =====================================================================================================================
SMART_EXITS = dict(
    se_rsi_slope=2.0,          # 15m RSI moving >= 2 points over the last 2 candles in our favour = strengthening
    se_delta_bars=3,           # look at the last 3 five-minute deltas...
    se_delta_strong=0.5,       # ...strong if they add up to >= 0.5x their usual size in our favour (weak if against)
    se_delta_invalid=1.5,      # ...and heavy selling into a long (or buying into a short) of 1.5x usual = invalid
    se_strong_score=2,         # total score >= +2 -> strong move
    se_weak_score=-2,          # total score <= -2 -> weak move
    se_invalid_score=-3,       # total score <= -3 (or heavy opposing delta while 1h/4h closes go against us) -> exit
    se_max_target_r=4.0,       # a strong move can push the target out to at most 4R (of the risk at entry)
    se_trail_after_r=1.0,      # only trail the stop on strong moves once the trade is >= 1R in profit
    se_be_after_r=0.5,         # on a weak move, once >= 0.5R in profit, the stop goes to at least breakeven
    se_near_target_r=0.25,     # within 0.25R of the target and the move still supportive (score >= 1)...
    se_hold_score=1,           # ...push the target to the next level and lock in half the open profit
    se_min_pull_r=0.45,        # a weak move never pulls the target closer than +0.45R after costs (no "target" wins at a loss)
    se_min_move_r=0.1,         # ignore stop/target nudges smaller than 0.1R (of the risk at entry)
    target_band=0.2,           # starting target: 1:1 after costs, but a 1h+ level that gives 0.8-1.2R wins (closest to 1:1)
)
BREAKEVEN = dict(
    be_trigger_r=0.75,         # you said 0.5R-1.0R: starts in the middle. Measured after costs, like the journal.
    be_cover_costs=True,       # True = stop goes where a stop-out nets ~$0 after fees + slippage; False = the entry price
)
TRENDLINES = dict(
    tl_tfs=("1h", "4h"),       # timeframes it draws lines on
    tl_lookback_h={"15m": 48, "1h": 7 * 24, "4h": 30 * 24},   # swing points used: last 2 days (15m), 7 days (1h), 30 days (4h)
    tl_target_tfs=("15m", "1h"),   # the target: in front of the next 15m / 1h trendline ahead
    tl_touch_atr=0.25,         # a line is broken by a close more than 0.25 x that timeframe's ATR beyond it
    tl_near_atr1h=0.5,         # "bounced off the line" = the reaction's extreme came within 0.5 x 1h ATR of it
    tl_break_fresh_bars=6,     # a breakout counts for 6 candles of its timeframe (6h on 1h, 24h on 4h)
    tl_flat_atr=0.05,          # a line moving < 0.05 x ATR per candle counts as flat (for naming triangles)
    tl_min_rr=0.45,            # stop and target come from the lines, not a set reward:risk: the trade only needs to pay
                               # at least 0.45R after costs
    tl_max_rr=4.0,             # next line more than 4R away -> the furthest closer line (4h too) within 4R, else 4R
)
FLOORS = dict(
    fc_tfs=("4h", "1d"),       # timeframes whose swing highs/lows become floors/ceilings
    fc_lookback_d={"15m": 2, "1h": 7, "4h": 30, "1d": 90},
    fc_target_tfs=("15m", "1h"),   # the target: in front of the next 15m / 1h floor or ceiling ahead (grouped swing points)
    fc_target_group_atr1h=0.5,     # ...15m/1h swing points within 0.5 x 1h ATR of each other are one level
    fc_group_atr1h=1.0,        # swing points within 1 x 1h ATR of each other are one level (more touches = stronger)
    fc_min_touches=1,          # 1 = any 4h/daily swing counts; raise to 2 to only use levels price respected twice
    fc_near_atr1h=0.5,         # the reaction must be within 0.5 x 1h ATR of the level
    fc_show=8,                 # how many of the nearest levels to draw on the chart
    fc_stop_atr1h=0.25,        # stop sits 0.25 x 1h ATR beyond the floor/ceiling it reacted at (or beyond the reaction's
                               # extreme if that went further)
    fc_min_rr=0.45,            # stop and target come from the levels, not a set reward:risk: at least 0.45R after costs
    fc_max_rr=4.0,             # next level more than 4R away -> the furthest closer one (4h/daily too) within 4R, else 4R
)
# Every copy's shared target rules (Project itself, the control group, keeps its original 1.5R floor and 1h+ level
# targets): aim for 1:1 after costs and only need 0.45R after costs. Each copy's own block above can change these.
COPY_RULES = dict(
    default_rr=1.0,            # 1:1 reward:risk after fees and slippage
    target_at_levels=False,    # not Project's old "nearest 1h+ level" target
    target_band=0.0,           # exactly 1:1 unless the copy says otherwise (Smart Exits: 0.2)
    min_rr=0.45,               # reward:risk isn't a reason to enter: at least 0.45R after costs
)
LEARNED_FILTER = dict(
    lf_wait_min=30,            # waiting for a better entry (memory's call): give up after 30 minutes
    lf_uses_project_memory=True,   # learn from Project's taken + skipped setups too (same signals, twice the evidence)
    lf_target_per_kind=2,      # target ideas offered to its brain: the nearest 2 of each kind (1h+ level, 4h/daily floor or
                               # ceiling, 15m/1h floor or ceiling, trendline) ahead...
    lf_target_min_rr=0.45,     # ...that pay at least 0.45R...
    lf_target_max_rr=4.0,      # ...and at most 4R after costs. It moves off 1:1 only when its memory proves one pays more
)

AMD = dict(
    amd_acc_bars=6,            # the accumulation range = highs/lows of the last 6 five-minute candles when Project finds
                               # the trade (30 min: the reaction and the candles around it)
    amd_wait_bars=36,          # wait up to 36 five-minute candles (3h) for the stop hunt, else forget the setup
    amd_sweep_min_atr=0.1,     # a stop hunt = trading at least 0.1 x the 5m ATR beyond the range
    amd_max_sweep_atr15=1.5,   # ...but more than 1.5 x the 15m ATR beyond it is a real move, not a hunt
    amd_reclaim_bars=3,        # 3 five-minute closes in a row beyond the range = real breakdown/breakout, not a hunt
    amd_dist_bars=12,          # after the hunt, the turn (distribution) must start within 12 candles (1h)
    amd_struct_bars=3,         # distribution starts = a 5m close beyond the highs (longs) / lows (shorts) of the last 3
    amd_max_reentries=1,       # after a stop-out that was a hunt, re-enter at most once per setup
    amd_block_h=4,             # after a stop-out that wasn't a hunt (or a re-entry stopped too), no new trades that way for 4h
)


def _hold(side):
    return 1 if side == "long" else -1


# =====================================================================================================================
# shared trade-management helpers
# =====================================================================================================================
def profit_r(pos, price, cfg):
    """Open profit in R after costs (entry fee paid + exit fee and slippage), same as the bot panel and journal."""
    exit_cost = price * pos["qty"] * (cfg["fee_pct"] + cfg["slippage_pct"]) / 100
    u = (price - pos["entry"]) * pos["qty"] * _hold(pos["side"]) - pos["fees"] - exit_cost
    return u / pos["risk_usd"] if pos["risk_usd"] else 0.0


def price_at_r(pos, r, cfg):
    """The price at which open profit (after costs) is r R."""
    q, f = pos["qty"], (cfg["fee_pct"] + cfg["slippage_pct"]) / 100
    want = r * pos["risk_usd"] + pos["fees"]
    if pos["side"] == "long":                     # (p - e) q - p q f = want
        return (want + pos["entry"] * q) / (q * (1 - f))
    return (pos["entry"] * q - want) / (q * (1 + f))


def breakeven_price(pos, cfg, cover_costs=True):
    """Where a stop-out nets ~$0: entry, plus enough to pay both fees and the exit slippage."""
    e = pos["entry"]
    if not cover_costs:
        return e
    f, s = cfg["fee_pct"] / 100, cfg["slippage_pct"] / 100
    return e * (1 + f) / ((1 - s) * (1 - f)) if pos["side"] == "long" else e * (1 - f) / ((1 + s) * (1 + f))


def tighter(pos, stop):
    """True if `stop` is closer to price than the current stop (stops only ever tighten)."""
    return stop > pos["stop"] if pos["side"] == "long" else stop < pos["stop"]


def move(pos, t, stop=None, target=None, why=""):
    """Change a trade's stop and/or target and remember why (the journal shows these). Returns a log line or None."""
    pos.setdefault("orig_stop", pos["stop"])
    pos.setdefault("orig_target", pos["target"])
    coin = pos.get("coin")
    parts = []
    if stop is not None and abs(stop - pos["stop"]) > 1e-9:
        parts.append(f"stop {fp(pos['stop'], coin)} -> {fp(stop, coin)}")
        pos["stop"] = float(stop)
    if target is not None and abs(target - pos["target"]) > 1e-9:
        parts.append(f"target {fp(pos['target'], coin)} -> {fp(target, coin)}")
        pos["target"] = float(target)
    if not parts:
        return None
    text = f"{', '.join(parts)} ({why})"
    pos.setdefault("mgmt", []).append(dict(t=int(t), what=text))
    del pos["mgmt"][:-40]
    return text


def _candle_ok(ctx, i, pos):
    """Only manage on candles that closed after the trade was opened (no look-back into the entry candle)."""
    return int(ctx.t5[i]) + M5 > int(pos["entry_time"])


# =====================================================================================================================
# 1) Project + Breakeven
# =====================================================================================================================
def be_manage_price(pos, price, t, cfg):
    """Live: checked every 2s against the coin's price."""
    if pos.get("be_done") or profit_r(pos, price, cfg) < cfg["be_trigger_r"]:
        return None
    pos["be_done"] = True
    be = breakeven_price(pos, cfg, cfg["be_cover_costs"])
    if not tighter(pos, be):
        return None
    return move(pos, t, stop=be, why=f"{cfg['be_trigger_r']:g}R in profit - stop to breakeven")


def be_manage_candle(ctx, i, pos, cfg):
    """Backtests / missed ticks: the 5m candle's best price reached the trigger. Only candles that started after the
    entry count (the entry candle's high/low may have printed before the trade existed)."""
    if int(ctx.t5[i]) < int(pos["entry_time"]):
        return None
    best = float(ctx.h[i]) if pos["side"] == "long" else float(ctx.l[i])
    return be_manage_price(pos, best, int(ctx.t5[i]) + M5, cfg)


# =====================================================================================================================
# 2) Project + Smart Exits
# =====================================================================================================================
def _liquidity(ctx, i, side, price):
    """Resting liquidity ahead of the trade: 1h+ swing / session highs (longs) or lows (shorts) and the near edge of
    opposing imbalance zones, recomputed every candle - so levels that appear during the trade count too."""
    highs, lows = ctx.levels_at(i)
    t0 = int(ctx.t5[i])
    a = np.searchsorted(ctx._zone_t, t0 - ctx.cfg["imb_max_age_h"] * H)
    b = np.searchsorted(ctx._zone_t, t0, side="right")
    if side == "long":
        lv = [(p, lb) for p, lb in highs if not lb.startswith("15m") and p > price]
        lv += [(zb, lb) for _, s, zb, zt, lb in ctx.zones[a:b] if s == "short" and zb > price]
    else:
        lv = [(p, lb) for p, lb in lows if not lb.startswith("15m") and p < price]
        lv += [(zt, lb) for _, s, zb, zt, lb in ctx.zones[a:b] if s == "long" and zt < price]
    return sorted(lv, key=lambda x: abs(x[0] - price))


def score_move(ctx, i, side, cfg):
    """How the move is doing right now: (+/- score, invalid?, plain-language parts)."""
    sg, t0 = _hold(side), int(ctx.t5[i])
    t_close = t0 + M5
    parts, score = [], 0
    # 15m RSI: strengthening or weakening in our direction (closed 15m candles only)
    c15 = ctx.c15[ctx.c15["timestamp"] + M15 <= t_close]["close"].to_numpy(dtype=float)
    r15 = base.rsi(c15) if len(c15) > 20 else np.array([])
    if len(r15) >= 3 and not np.isnan(r15[-3]):
        slope = (r15[-1] - r15[-3]) * sg
        s = 1 if slope >= cfg["se_rsi_slope"] else -1 if slope <= -cfg["se_rsi_slope"] else 0
        score += s
        parts.append(f"15m RSI {r15[-1]:.0f} {'strengthening' if s > 0 else 'weakening' if s < 0 else 'flat'}")
    # 1h / 4h closes: closing beyond the previous candle's high/low with us (+1) or against us (-1)
    htf = 0
    for name, df, ms in (("1h", ctx.c1h, H), ("4h", ctx.c4h, 4 * H)):
        x = df[df["timestamp"] + ms <= t_close]
        if len(x) >= 2:
            last, prev = x.iloc[-1], x.iloc[-2]
            up, dn = last["close"] > prev["high"], last["close"] < prev["low"]
            v = (1 if up else -1 if dn else 0) * sg
            htf += v
            parts.append(f"{name} close {'with us' if v > 0 else 'against us' if v < 0 else 'inside'}")
    score += htf
    # futures delta over the last few 5m candles, vs its usual size
    ts = ctx.t5[max(0, i - 47):i + 1]
    ds = [ctx.delta.get(int(t)) for t in ts]
    ds = [d for d in ds if d is not None]
    invalid = False
    n = cfg["se_delta_bars"]
    if len(ds) >= n + 5:
        usual = float(np.mean(np.abs(ds))) or 1e-9
        rel = sum(ds[-n:]) / (n * usual) * sg
        s = 1 if rel >= cfg["se_delta_strong"] else -1 if rel <= -cfg["se_delta_strong"] else 0
        score += s
        invalid = rel <= -cfg["se_delta_invalid"] and htf < 0
        parts.append(f"delta {'supports' if s > 0 else 'opposes' if s < 0 else 'neutral'} ({rel:+.1f}x usual)")
    return score, invalid or score <= cfg["se_invalid_score"], parts


def se_manage_candle(ctx, i, pos, cfg):
    """Re-judge an open trade on a 5m close. Returns None, a log line, or ('exit', why)."""
    if not _candle_ok(ctx, i, pos):
        return None
    side, sg = pos["side"], _hold(pos["side"])
    c, t = float(ctx.c[i]), int(ctx.t5[i]) + M5
    score, invalid, parts = score_move(ctx, i, side, cfg)
    pr = profit_r(pos, c, cfg)
    why = f"score {score:+d}: " + ", ".join(parts)
    pos["mgmt_score"] = dict(t=t, score=score, why=why)
    if invalid:
        return ("exit", f"move invalidated - {why}")
    cost = base.round_trip_cost(c, cfg)
    levels = _liquidity(ctx, i, side, c)
    sbuf, tbuf = ctx.sbuf(c), ctx.tbuf(c)
    risk0 = abs(pos["entry"] - pos.get("orig_stop", pos["stop"]))
    cost0 = base.round_trip_cost(pos["entry"], cfg)            # 1R = the risk at entry, costs included
    cap = pos["entry"] + sg * cfg["se_max_target_r"] * (risk0 + cost0)
    beyond = lambda p, q: (p - q) * sg > 0                     # p is further in our direction than q
    new_stop, new_tgt, notes = None, None, []
    near_tgt = abs(pos["target"] - c) <= cfg["se_near_target_r"] * (risk0 + cost0)
    if score >= cfg["se_strong_score"] or (near_tgt and score >= cfg["se_hold_score"]):
        nxt = [p for p, _ in levels if beyond(p, pos["target"] + sg * tbuf)]
        if nxt:
            p = min(nxt, key=lambda x: abs(x - c)) - sg * tbuf
            p = min(p, cap) if side == "long" else max(p, cap)
            if beyond(p, pos["target"]):
                new_tgt = p
                notes.append("strong move - target pushed to the next liquidity level")
        if near_tgt:
            lock = pos["entry"] + 0.5 * (c - pos["entry"])
            if beyond(c, lock) and tighter(pos, lock):
                new_stop = lock
                notes.append("near the target and still strong - locked in half the open profit")
        elif pr >= cfg["se_trail_after_r"]:
            sw = ctx.sw15_lo if side == "long" else ctx.sw15_hi
            known = [p for ct, p, _ in sw if ct <= t]
            if known:
                trail = known[-1] - sg * sbuf
                if beyond(c, trail) and tighter(pos, trail):
                    new_stop = trail
                    notes.append("strong move - trailed the stop behind the last 15m swing")
    elif score <= cfg["se_weak_score"]:
        floor = price_at_r(pos, cfg["se_min_pull_r"], cfg)      # a pulled-in target must still be a real win
        ahead = [p for p, _ in levels if beyond(p - sg * tbuf, c + sg * cost) and beyond(p - sg * tbuf, floor)
                 and beyond(pos["target"], p)]
        if ahead:
            p = min(ahead, key=lambda x: abs(x - c)) - sg * tbuf
            new_tgt = p
            notes.append("weak move - target pulled in to the nearest liquidity level")
        if pr >= cfg["se_be_after_r"]:
            be = breakeven_price(pos, cfg)
            if tighter(pos, be) and beyond(c, be):
                new_stop = be
                notes.append("weak move while in profit - stop to breakeven")
        else:
            sw = ctx.sw15_lo if side == "long" else ctx.sw15_hi
            known = [p for ct, p, _ in sw if ct <= t]
            if known:
                tight = known[-1] - sg * sbuf
                if beyond(c, tight) and tighter(pos, tight):
                    new_stop = tight
                    notes.append("weak move - stop tightened to the last 15m swing")
    small = cfg["se_min_move_r"] * risk0                       # tiny nudges every candle only clutter the log
    if new_stop is not None and abs(new_stop - pos["stop"]) < small:
        new_stop = None
    if new_tgt is not None and abs(new_tgt - pos["target"]) < small:
        new_tgt = None
    if new_stop is None and new_tgt is None:
        return None
    notes = [n for n in notes if ("target p" in n and new_tgt is not None) or ("target p" not in n and new_stop is not None)]
    return move(pos, t, stop=new_stop, target=new_tgt, why="; ".join(notes) + f" [{why}]")


# =====================================================================================================================
# stop and target from levels (Trendlines, Floors/Ceilings): the next line/level is the target, the line/level the
# trade reacted off (or the reaction's extreme beyond it) is where the stop goes - no fixed reward:risk
# =====================================================================================================================
class LevelPlanMixin:
    def _judge_open(self, i, w):
        """Project's checklist for this watch, with its fixed reward:risk rule switched off (we redo that check)."""
        saved = self.cfg
        self.cfg = dict(saved, min_rr=-1e9)
        try:
            return P.Context._judge(self, i, w)
        finally:
            self.cfg = saved

    def _extreme(self, i, w):
        """The reaction's (or correction's) extreme so far, including this candle, and when it happened."""
        side, ti = w["side"], int(self.t5[i])
        now_ext = float(self.l[i]) if side == "long" else float(self.h[i])
        if w["kind"] == "REVERSAL":
            prev, prev_t = w["extreme"], w.get("extreme_t", w["armed_t"] - M5)
        elif w.get("active"):
            prev, prev_t = w["corr"], w.get("corr_t") or w.get("activated_t", ti + M5) - M5
        else:
            prev, prev_t = None, None
        if prev is None or ((now_ext < prev) if side == "long" else (now_ext > prev)):
            return now_ext, ti
        return prev, prev_t

    def level_target(self, c, stop, side, levels, closer, min_rr, max_rr, what):
        """(target, why): in front of the next of `levels` ahead. If that pays more than max_rr (after costs), the
        furthest of levels + closer that pays min_rr..max_rr instead; none -> exactly max_rr. Nothing ahead -> the
        furthest closer idea in range, else 1:1."""
        cfg, sg = self.cfg, (1 if side == "long" else -1)
        cost, tb = base.round_trip_cost(c, cfg), self.tbuf(c)
        ahead = lambda lv: sorted(((p - sg * tb, nm, p) for p, nm in lv if (p - c) * sg > 2 * cost + tb),
                                  key=lambda x: abs(x[0] - c))
        main = ahead(levels)
        if main:
            tp, nm, p = main[0]
            rr = base.net_rr(c, stop, tp, cfg)
            if rr <= max_rr + 1e-9:
                return tp, f"in front of the next {nm} {fp(p)}"
            why = f"the next {nm} ({fp(p)}) is {rr:.1f}R away, over {max_rr:g}R"
        else:
            why = f"no {what} ahead"
        pool = [(base.net_rr(c, stop, tp, cfg), tp, nm, p) for tp, nm, p in ahead(levels) + ahead(closer)]
        pool = [x for x in pool if min_rr <= x[0] <= max_rr + 1e-9]
        if pool:
            rr, tp, nm, p = max(pool, key=lambda x: x[0])
            return tp, f"{why} - in front of the {nm} {fp(p)} instead"
        if main:                                          # far away with nothing in between: cap it at max_rr
            return c + sg * (max_rr * (abs(c - stop) + cost) + cost), f"{why} - capped at {max_rr:g}R"
        return P.one_to_one(c, stop, side, cfg), f"{why} - 1:1"

    def _plan(self, i, w, checks, sig, stop_ref, stop_why, levels, min_rr, what, closer=(), max_rr=None):
        """Swap Project's stop/target/R:R for level-based ones. stop_ref: price the stop must sit beyond (None = keep
        Project's stop). levels: [(price, name)] - the nearest one beyond price in the trade's direction is the target
        (with max_rr: see level_target)."""
        side, c = w["side"], float(self.c[i])
        sg = 1 if side == "long" else -1
        cfg = self.cfg
        cost = base.round_trip_cost(c, cfg)
        ext, _ = self._extreme(i, w)
        if stop_ref is None:
            ref = ext
            stop_why = "beyond the " + ("reaction's extreme" if w["kind"] == "REVERSAL" else "correction's extreme")
        else:
            ref = min(stop_ref, ext) if side == "long" else max(stop_ref, ext)
        stop = self.widen(i, c, ref - sg * self.sbuf(c), side)
        if max_rr is not None:                            # the next line/level ahead, closer ideas past max_rr
            target, tgt_why = self.level_target(c, float(stop), side, levels, closer, min_rr, max_rr, what)
        elif cfg.get("target_at_levels", True):          # the next line/level ahead, however far
            ahead = sorted(((p, nm) for p, nm in levels if (p - c) * sg > 2 * cost + self.tbuf(c)), key=lambda x: abs(x[0] - c))
            if ahead:
                p, nm = ahead[0]
                target, tgt_why = p - sg * self.tbuf(c), f"in front of the next {nm} {fp(p)}"
            else:
                target, tgt_why = self._target(i, side, c, stop), f"no {what} ahead - Project's target"
        else:                                             # aim for 1:1; a line/level that lands at 0.8-1.2R wins
            target, nm = P.band_target(c, float(stop), side, levels, cfg, self.tbuf(c))
            tgt_why = (f"in front of a {nm} (within {cfg['target_band']:g}R of 1:1)" if nm else
                       f"1:1 - no {what} within {cfg['target_band']:g}R of it")
        rr = base.net_rr(c, float(stop), float(target), cfg)
        good = (stop < c < target) if side == "long" else (target < c < stop)
        chk = _chk(f"Stop and target at {what} (reward:risk >= {min_rr:g} after costs)", good and rr >= min_rr,
                   f"{rr:.2f} - stop {fp(stop)} ({stop_why}), target {fp(target)} ({tgt_why})")
        checks = [x for x in checks if not x["name"].startswith("Reward:risk")] + [chk]
        ready = all(x["ok"] is True for x in checks)
        if ready:
            # Project's own signal is missing only when its (now replaced) reward:risk check was what failed
            reasons = dict(sig.reasons) if sig is not None else dict(kind=w["kind"].lower(), origin=w["origin"])
            sig = base.Signal(w["kind"], side, int(self.t5[i]) + M5, c, float(stop), float(target),
                              dict(reasons, stop=f"{fp(stop)} - {stop_why}", target=f"{fp(target)} - {tgt_why}"))
        return checks, ready, (sig if ready else None)


# =====================================================================================================================
# trendlines (drawn per timeframe from swing points)
# =====================================================================================================================
TF_MS = {"15m": M15, "1h": H, "4h": 4 * H}


class TrendlineMixin:
    """Drawing trendlines from swing points (used by the Trendlines copy and, for target ideas, the Learned Filter)."""

    def _tl_setup(self):
        self.atr4h = wilder_atr(*(self.c4h[x].to_numpy(dtype=float) for x in ("high", "low", "close"))) if len(self.c4h) else np.array([])
        self._tl_cache = {}

    def _tf(self, tf):
        return {"15m": (self.c15, self.sw15_hi, self.sw15_lo, self.atr15, M15),
                "1h": (self.c1h, self.sw1h_hi, self.sw1h_lo, self.atr1h, H),
                "4h": (self.c4h, self.sw4h_hi, self.sw4h_lo, self.atr4h, 4 * H)}[tf]

    def all_tl_tfs(self):
        cfg = self.cfg
        return tuple(dict.fromkeys(tuple(cfg.get("tl_target_tfs", ())) + tuple(cfg.get("tl_tfs", ()))))

    def atr_tf_at(self, tf, t):
        return {"15m": self.atr15_at, "1h": self.atr1h_at, "4h": self.atr4h_at}[tf](t)

    def trendlines(self, t, tfs=None):
        """Lines drawn from candles that had closed by time t: [{tf, kind (resistance/support), t1, p1, t2, p2,
        slope (per ms), broken_t (or None), touches}] plus a pattern name per timeframe."""
        out, patterns = [], {}
        for tf in (tfs or self.all_tl_tfs()):
            df, sh, sl, atr, ms = self._tf(tf)
            n = int(np.searchsorted(df["timestamp"].to_numpy() + ms, t, side="right"))
            key = (tf, n)
            if key not in self._tl_cache:                  # lines only change when a new candle of that timeframe closes
                t_key = int(df["timestamp"].iloc[n - 1]) + ms if n else t
                self._tl_cache[key] = self._lines_tf(tf, df.iloc[:n], sh, sl, atr[:n] if len(atr) else atr, ms, t_key)
                if len(self._tl_cache) > 64:
                    self._tl_cache = {key: self._tl_cache[key]}
            lines = [dict(x, t2=int(t), p2=x["p1"] + x["slope"] * (t - x["t1"])) for x in self._tl_cache[key]]
            out += lines
            patterns[tf] = self._pattern(tf, lines, atr[n - 1] if n else 0)
        return out, patterns

    def _lines_tf(self, tf, df, sh, sl, atr, ms, t):
        if len(df) < 10:
            return []
        cfg = self.cfg
        a = float(atr[-1]) if len(atr) else 0.0
        tol = cfg["tl_touch_atr"] * a
        ts = df["timestamp"].to_numpy(dtype=np.int64)
        cl = df["close"].to_numpy(dtype=float)
        since = t - cfg["tl_lookback_h"][tf] * H
        res = []
        for kind, pts in (("resistance", sh), ("support", sl)):
            known = [(ct, p, cand_t) for ct, p, cand_t in pts if ct <= t and cand_t >= since][-4:]
            best = None
            for jb in range(len(known) - 1, 0, -1):            # newest point first, pair it with an earlier one
                for ja in range(jb - 1, -1, -1):
                    (_, pa, ta), (_, pb, tb) = known[ja], known[jb]
                    if tb <= ta:
                        continue
                    s = (pb - pa) / (tb - ta)
                    k0, k1 = np.searchsorted(ts, ta), np.searchsorted(ts, tb)
                    line = pa + s * (ts[k0:k1] - ta)
                    bad = (cl[k0:k1] > line + tol).any() if kind == "resistance" else (cl[k0:k1] < line - tol).any()
                    if bad:
                        continue
                    touches = sum(1 for _, p, tc in known if tc >= ta and abs(p - (pa + s * (tc - ta))) <= tol)
                    best = (ta, pa, tb, pb, s, touches)
                    break
                if best:
                    break
            if not best:
                continue
            ta, pa, tb, pb, s, touches = best
            # first close beyond the line after its second point = the breakout / breakdown
            k1 = int(np.searchsorted(ts, tb, side="right"))
            after = pa + s * (ts[k1:] - ta)
            brk = np.where(cl[k1:] > after + tol)[0] if kind == "resistance" else np.where(cl[k1:] < after - tol)[0]
            broken_t = int(ts[k1 + brk[0]] + ms) if len(brk) else None
            res.append(dict(tf=tf, kind=kind, t1=int(ta), p1=float(pa), t2=int(t), p2=float(pa + s * (t - ta)),
                            slope=float(s), broken_t=broken_t, touches=int(touches)))
        return res

    def _pattern(self, tf, lines, atr):
        r = next((x for x in lines if x["kind"] == "resistance" and not x["broken_t"]), None)
        s = next((x for x in lines if x["kind"] == "support" and not x["broken_t"]), None)
        if not r or not s or not atr:
            return None
        ms = TF_MS[tf]
        flat = self.cfg["tl_flat_atr"] * atr
        rs, ss = r["slope"] * ms, s["slope"] * ms
        rf, sf = abs(rs) < flat, abs(ss) < flat
        if rf and ss > 0:
            return "ascending triangle"
        if sf and rs < 0:
            return "descending triangle"
        if rs < 0 < ss:
            return "symmetrical triangle"
        if rs > 0 and ss > 0:
            return "rising wedge" if ss > rs else "rising channel"
        if rs < 0 and ss < 0:
            return "falling wedge" if rs < ss else "falling channel"
        return None

    def atr4h_at(self, t):
        return self._atr_at(t, self.c4h["timestamp"].to_numpy(dtype=np.int64), self.atr4h, 4 * H)


# =====================================================================================================================
# 3) Project + Trendlines
# =====================================================================================================================
class TrendlineContext(LevelPlanMixin, TrendlineMixin, P.Context):
    """Project + a 1h/4h trendline requirement; stop beyond the line it reacted off, target at the next 15m/1h line."""

    def _extra(self):
        self._tl_setup()

    def trendline_view(self, i, side, ext, ext_t=None):
        """(supported?, detail, target cap or None) for a trade in `side` whose reaction extreme was `ext`, made by
        the 5m candle starting at ext_t. A bounce is measured against where the line was AT THAT TIME (a sloped
        line has moved since); the close is compared with where the line is now."""
        ok, detail, cap, _, _ = self.trendline_scan(i, side, ext, ext_t)
        return ok, detail, cap

    def trendline_scan(self, i, side, ext, ext_t=None):
        """trendline_view plus where the stop and target go: (ok, detail, cap, stop_ref, levels). stop_ref = just beyond
        the line(s) the trade is backed by (a close past it by tl_touch_atr would break the line); levels = every
        other line's price now, the next one ahead is the target."""
        cfg = self.cfg
        t = int(self.t5[i]) + M5
        c = float(self.c[i])
        lines, pats = self.trendlines(t)
        gate_tfs = tuple(cfg["tl_tfs"])
        near = cfg["tl_near_atr1h"] * self.atr1h_at(t)
        val = lambda x, tt: x["p1"] + x["slope"] * (tt - x["t1"])
        fresh = lambda x: x["broken_t"] and t - x["broken_t"] <= cfg["tl_break_fresh_bars"] * TF_MS[x["tf"]]
        good, bad, cap, backing, levels = [], [], None, [], []
        ext_t = int(self.t5[i]) if ext_t is None else int(ext_t)
        sg = 1 if side == "long" else -1
        for x in lines:
            v = val(x, t)
            pat = pats.get(x["tf"])
            nm = f"{x['tf']} {'rising' if x['slope'] > 0 else 'falling'} {x['kind']}" + (f" ({pat})" if pat else "")
            tol = cfg["tl_touch_atr"] * self.atr_tf_at(x["tf"], t)
            with_us = (x["kind"] == "support") == (side == "long")         # support for longs, resistance for shorts
            backs = False
            if x["tf"] not in gate_tfs:                   # 15m lines: target ideas only, never the entry gate
                pass
            elif not x["broken_t"]:
                if with_us and abs(ext - val(x, ext_t)) <= near and ((c > v) if side == "long" else (c < v)):
                    good.append(f"bounced off {nm} at {fp(val(x, ext_t))}")
                    backs = True
                elif not with_us and ((v > c) if side == "long" else (v < c)):
                    p = v - self.tbuf(c) if side == "long" else v + self.tbuf(c)
                    cap = p if cap is None else (min(cap, p) if side == "long" else max(cap, p))
            elif fresh(x):
                if not with_us and ((c > v) if side == "long" else (c < v)):
                    good.append(f"broke {'above' if side == 'long' else 'below'} {nm} ({fp(v)}) at {base.time_utc(x['broken_t'])} UTC")
                    backs = True                          # the broken line now holds price up (down for shorts)
                elif with_us:
                    bad.append(f"{nm} just broke against the trade at {base.time_utc(x['broken_t'])} UTC")
            if backs:
                backing.append((v - sg * tol, nm))
            else:
                levels.append((v, f"{x['tf']} trendline"))
        stop_ref = (min(p for p, _ in backing) if side == "long" else max(p for p, _ in backing)) if backing else None
        if bad:
            return False, "; ".join(bad), cap, stop_ref, levels
        if good:
            return True, "; ".join(good), cap, stop_ref, levels
        if not any(x["tf"] in gate_tfs for x in lines):
            return False, "no 1h/4h trendline drawn yet (needs swing points)", cap, stop_ref, levels
        return False, "no bounce off or fresh breakout through a 1h/4h trendline", cap, stop_ref, levels

    def _judge(self, i, w):
        checks, ready, sig = self._judge_open(i, w)
        side = w["side"]
        ext, ext_t = self._extreme(i, w)
        ok, detail, cap, stop_ref, levels = self.trendline_scan(i, side, ext, ext_t)
        checks.insert(len(checks) - 1, _chk("1h/4h trendline backs the trade (bounce or breakout)", ok, detail))
        why = "beyond the trendline it " + ("bounced off" if "bounced" in detail else "broke through")
        tgt_tfs = tuple(self.cfg["tl_target_tfs"])
        main = [x for x in levels if x[1].split()[0] in tgt_tfs]          # 15m / 1h lines: the target
        closer = [x for x in levels if x[1].split()[0] not in tgt_tfs]    # 4h lines: closer ideas when that's > 4R
        checks, ready, sig = self._plan(i, w, checks, sig, stop_ref, why, main, self.cfg["tl_min_rr"], "trendlines",
                                        closer=closer, max_rr=self.cfg["tl_max_rr"])
        if ready and sig is not None:
            sig.reasons["trendline"] = detail
        return checks, ready, sig

    def drawings(self, i):
        t = int(self.t5[i]) + M5
        lines, pats = self.trendlines(t)
        return [dict(type="line", tf=x["tf"], kind=x["kind"], t1=x["t1"], p1=x["p1"], t2=x["t2"], p2=x["p2"],
                     broken=bool(x["broken_t"]), label=f"{x['tf']} {x['kind']}" + (f" · {pats[x['tf']]}" if pats.get(x["tf"]) else "")
                     + (" · broken" if x["broken_t"] else "")) for x in lines]


# =====================================================================================================================
# floors / ceilings (grouped swing levels)
# =====================================================================================================================
class FloorLevelMixin:
    """Floors and ceilings: swing highs/lows of chosen timeframes, grouped when they line up."""

    def _fc_setup(self):
        c4 = self.c4h
        if len(c4):
            g = c4.groupby(c4["timestamp"] // D * D)
            self.c1d = pd.DataFrame(dict(timestamp=g["timestamp"].first() // D * D, open=g["open"].first(),
                                         high=g["high"].max(), low=g["low"].min(), close=g["close"].last())).reset_index(drop=True)
            self.c1d = self.c1d[self.c1d["timestamp"] + D <= int(c4["timestamp"].iloc[-1]) + 4 * H].reset_index(drop=True)
        else:
            self.c1d = c4
        k = self.cfg["swing_lookback"]
        self.sw1d_hi, self.sw1d_lo = base.swings(self.c1d, k) if len(self.c1d) > 2 * k + 1 else ([], [])
        self._fc_cache = {}

    def floors_ceilings(self, t, tfs=None):
        """Levels known at time t: [{price, touches, tfs}] (role decided by where price is). tfs: which timeframes'
        swings (default fc_tfs = 4h + daily)."""
        cfg = self.cfg
        tfs = tuple(tfs or cfg["fc_tfs"])
        src = {"15m": (self.c15, M15, self.sw15_hi, self.sw15_lo), "1h": (self.c1h, H, self.sw1h_hi, self.sw1h_lo),
               "4h": (self.c4h, 4 * H, self.sw4h_hi, self.sw4h_lo), "1d": (self.c4h, 4 * H, self.sw1d_hi, self.sw1d_lo)}
        df, ms = min((src[tf][:2] for tf in tfs), key=lambda x: x[1])
        n = int(np.searchsorted(df["timestamp"].to_numpy() + ms, t, side="right"))
        key = (tfs, n)
        cache = self._fc_cache
        if key in cache:
            return cache[key]
        if n:                                             # levels only change when a candle closes: judge as of then
            t = int(df["timestamp"].iloc[n - 1]) + ms
        pts = []
        for tf in tfs:
            hi, lo = src[tf][2:]
            since = t - cfg["fc_lookback_d"][tf] * D
            seen = {p for p, _ in pts}                    # a daily swing is usually also a 4h swing: count it once
            pts += [(p, tf) for ct, p, ctime in hi + lo if ct <= t and ctime >= since and p not in seen]
        grp = cfg["fc_group_atr1h"] if set(tfs) & {"4h", "1d"} else cfg.get("fc_target_group_atr1h", cfg["fc_group_atr1h"])
        tol = grp * self.atr1h_at(t)
        pts.sort()
        groups = []
        for p, tf in pts:
            if groups and p - groups[-1]["hi"] <= tol:
                g = groups[-1]
                g["pts"].append(p)
                g["hi"] = p
                g["tfs"].add(tf)
            else:
                groups.append(dict(pts=[p], hi=p, tfs={tf}))
        out = [dict(price=float(np.mean(g["pts"])), touches=len(g["pts"]), tfs="+".join(sorted(g["tfs"])))
               for g in groups if len(g["pts"]) >= cfg["fc_min_touches"]]
        if len(cache) > 8:
            cache.clear()
        cache[key] = out
        return out


# =====================================================================================================================
# 4) Project + Floors/Ceilings
# =====================================================================================================================
class FloorsContext(LevelPlanMixin, FloorLevelMixin, P.Context):
    """Project, but a reaction only counts at a higher-timeframe floor or ceiling; stop beyond that level, target at
    the next 15m/1h floor/ceiling."""

    def _extra(self):
        self._fc_setup()

    def levels_at(self, j):
        """Project's levels plus the floors (below the previous close) and ceilings (above it)."""
        highs, lows = super().levels_at(j)
        prev = float(self.c[j - 1]) if j > 0 else float(self.c[j])
        lb = slice(max(0, j - self.cfg["sweep_fresh_bars"]), j)
        mx, mn = (self.c[lb].max(), self.c[lb].min()) if lb.stop > lb.start else (-np.inf, np.inf)
        for lv in self.floors_ceilings(int(self.t5[j])):
            if (lv["price"] > prev and mx >= lv["price"]) or (lv["price"] <= prev and mn <= lv["price"]):
                continue                                  # closed beyond it in the last hour - broken for now
            lab = f"{lv['tfs']} {'ceiling' if lv['price'] > prev else 'floor'} ({lv['touches']}x)"
            (highs if lv["price"] > prev else lows).append((lv["price"], lab))
        return highs, lows

    def _arm(self, j):
        before = {w["id"] for w in self.mem["watches"]}
        recent_before = list(self.mem["recent"])
        super()._arm(j)
        t = int(self.t5[j]) + M5
        near = self.cfg["fc_near_atr1h"] * self.atr1h_at(t)
        prev = float(self.c[j - 1]) if j > 0 else float(self.c[j])
        lv = self.floors_ceilings(int(self.t5[j]))
        drop = set()
        for w in self.mem["watches"]:
            if w["id"] in before or w["kind"] != "REVERSAL":
                continue
            side = w["side"]
            cand = [x for x in lv if ((x["price"] > prev - near) if side == "short" else (x["price"] < prev + near))
                    and min(abs(x["price"] - w["ref"]), abs(x["price"] - w["extreme"])) <= near]
            if not cand:
                drop.add(w["id"])
                continue
            x = max(cand, key=lambda z: (z["touches"], -abs(z["price"] - w["ref"])))
            w["htf"] = f"{x['tfs']} {'ceiling' if side == 'short' else 'floor'} {fp(x['price'])} ({x['touches']} touch{'es' if x['touches'] > 1 else ''})"
            w["htf_price"] = x["price"]
            for ch in self.mem["watches"]:
                if ch.get("parent") == w["id"]:
                    ch["htf"] = w["htf"] + " - continuing after the reaction there"
        dropped = [w for w in self.mem["watches"] if w["id"] in drop]
        self.mem["watches"] = [w for w in self.mem["watches"] if w["id"] not in drop and w.get("parent") not in drop]
        # Project remembers every spot it just armed so it doesn't re-arm there for an hour. A reaction this bot
        # threw away (not at a 4h/daily level) must not block a real floor/ceiling reaction nearby, so forget it.
        gone = {(w["side"], w["ref"], w["armed_t"]) for w in dropped}
        self.mem["recent"] = [x for x in self.mem["recent"] if x in recent_before or tuple(x) not in gone]

    def _judge(self, i, w):
        checks, ready, sig = self._judge_open(i, w)
        htf = w.get("htf")
        checks.insert(1, _chk("Reaction at a higher-timeframe floor/ceiling (4h / daily)", bool(htf),
                              htf or "not at a 4h/daily level"))
        side, t = w["side"], int(self.t5[i]) + M5
        lvl = w.get("htf_price") if w["kind"] == "REVERSAL" else None   # continuation: stop beyond the correction
        tol = self.cfg["fc_group_atr1h"] * self.atr1h_at(t)
        stop_ref = None if lvl is None else lvl - (1 if side == "long" else -1) * self.cfg["fc_stop_atr1h"] * self.atr1h_at(t)
        role = "ceiling" if side == "long" else "floor"
        pick = lambda lv: [(x["price"], f"{x['tfs']} {role} ({x['touches']}x)") for x in lv if lvl is None or abs(x["price"] - lvl) > tol]
        main = pick(self.floors_ceilings(t, self.cfg["fc_target_tfs"]))   # 15m / 1h floors+ceilings: the target
        closer = pick(self.floors_ceilings(t))                            # 4h / daily: closer ideas when that's > 4R
        why = f"beyond the {'floor' if side == 'long' else 'ceiling'} {fp(lvl)}" if lvl is not None else None
        checks, ready, sig = self._plan(i, w, checks, sig, stop_ref, why, main, self.cfg["fc_min_rr"], "floors/ceilings",
                                        closer=closer, max_rr=self.cfg["fc_max_rr"])
        if ready and sig is not None:
            sig.reasons["htf_level"] = htf
        return checks, ready, sig

    def drawings(self, i):
        c = float(self.c[i])
        lv = sorted(self.floors_ceilings(int(self.t5[i]) + M5), key=lambda x: abs(x["price"] - c))[:self.cfg["fc_show"]]
        return [dict(type="level", price=x["price"], role="ceiling" if x["price"] > c else "floor",
                     label=f"{x['tfs']} {'ceiling' if x['price'] > c else 'floor'} ({x['touches']}x)") for x in lv]


# =====================================================================================================================
# 5) Project + AMD (accumulation, manipulation, distribution)
# =====================================================================================================================
class AMDContext(P.Context):
    """Project finds the trade; this copy waits for the stop hunt (manipulation), re-checks the trade, and enters when
    price starts the real move (distribution). Its state lives in the per-coin memory next to Project's watches:
    mem["amd"] (setups being followed), mem["amd_block"] (side -> no new trades that way until), mem["trades"] (this
    coin's recent trades, put there by the terminal before every candle - how it learns about a stop-out)."""

    PHASES = {"acc": "waiting for the stop hunt", "sweep": "stop hunt seen - waiting for the turn",
              "entered": "in the trade", "stopped": "stopped out - was it a hunt?"}

    def _extra(self):
        self.mem.setdefault("amd", [])
        self.mem.setdefault("amd_block", {})
        self.mem.setdefault("amd_last_t", None)
        self.mem.setdefault("trades", [])
        self.amd_cards = []

    # ---- helpers (long/short mirrored: "beyond" = further in the losing direction of the trade) ----
    @staticmethod
    def _past(side, a, b):
        """True if price a is beyond level b on the losing side (below for longs, above for shorts)."""
        return a < b if side == "long" else a > b

    def _far(self, side, j):
        return float(self.l[j]) if side == "long" else float(self.h[j])

    def _new_setup(self, i, sig):
        k = self.cfg["amd_acc_bars"]
        a = max(0, i - k + 1)
        lo, hi = float(self.l[a:i + 1].min()), float(self.h[a:i + 1].max())
        t_close = int(self.t5[i]) + M5
        return dict(id=self._new_id(), setup=sig.setup, side=sig.side, found_t=t_close, plan_entry=sig.entry,
                    plan_stop=sig.stop, target=sig.target, reasons=dict(sig.reasons), acc_lo=lo, acc_hi=hi,
                    edge=lo if sig.side == "long" else hi, until=t_close + self.cfg["amd_wait_bars"] * M5,
                    trend=self.trend(int(self.t5[i])), phase="acc", sweep=None, sweep_t=None, beyond=0, reentries=0,
                    entry_t=None, note="")

    def _block(self, side, t, why, s=None):
        self.mem["amd_block"][side] = t + self.cfg["amd_block_h"] * H
        if s is not None:
            s["phase"], s["note"] = "done", why

    def _walk(self, s, j):
        """Move one setup forward by candle j (no entries here)."""
        cfg, side = self.cfg, s["side"]
        t0 = int(self.t5[j])
        t_close = t0 + M5
        if t_close <= s["found_t"] or s["phase"] in ("done", "entered"):
            return
        h, l, c = float(self.h[j]), float(self.l[j]), float(self.c[j])
        if s["phase"] == "stopped":
            if t_close <= s["stop_t"]:
                return
            s["phase"], s["sweep"], s["sweep_t"], s["beyond"] = "sweep", self._far(side, j), t0, 0
            # the level the hunt went through is the trade's stop: price must close back inside it
        if s["phase"] == "acc":
            if (h >= s["target"]) if side == "long" else (l <= s["target"]):
                s["phase"], s["note"] = "done", "went to the target without a stop hunt"
                return
            if t_close > s["until"]:
                s["phase"], s["note"] = "done", "no stop hunt in time"
                return
            far = self._far(side, j)
            if self._past(side, far, s["edge"] - (1 if side == "long" else -1) * cfg["amd_sweep_min_atr"] * float(self.atr[j])):
                s["phase"], s["sweep"], s["sweep_t"], s["beyond"] = "sweep", far, t0, 0
            else:                                         # still accumulating: the range can stretch away from the edge
                s["acc_hi"], s["acc_lo"] = max(s["acc_hi"], h), min(s["acc_lo"], l)
                return
        # phase "sweep": follow the hunt
        far = self._far(side, j)
        if self._past(side, far, s["sweep"]):
            s["sweep"] = far
        deep = abs(s["sweep"] - s["edge"])
        # not a hunt but a real move: before an entry the setup is just dropped; after a stop-out (re-entry watch)
        # that direction is also avoided for a while - as you asked
        end = (lambda why: self._block(side, t_close, why + " - avoiding this direction", s)) if s["reentries"] else \
              (lambda why: s.update(phase="done", note=why))
        if deep > cfg["amd_max_sweep_atr15"] * self.atr15_at(t_close):
            end(f"pushed {fp(deep)} through the {'stop' if s['reentries'] else 'range'} - a real move, not a stop hunt")
            return
        s["beyond"] = s["beyond"] + 1 if self._past(side, c, s["edge"]) else 0
        if s["beyond"] >= cfg["amd_reclaim_bars"]:
            end(f"{cfg['amd_reclaim_bars']} closes beyond the {'stop' if s['reentries'] else 'range'} - a real "
                f"{'breakdown' if side == 'long' else 'breakout'}, not a stop hunt")
            return
        if (t_close - s["sweep_t"]) // M5 > cfg["amd_dist_bars"]:
            if s["reentries"]:                            # stopped out and price never turned: avoid this direction
                self._block(side, t_close, "stopped out and price never turned - avoiding this direction", s)
            else:
                s["phase"], s["note"] = "done", "price never turned after the stop hunt"
            return
        if (h >= s["target"]) if side == "long" else (l <= s["target"]):
            s["phase"], s["note"] = "done", "reached the target without us"

    def _judge_amd(self, i, s):
        """Checklist for one setup on candle i (the distribution entry) + the signal if everything passes."""
        cfg, side = self.cfg, s["side"]
        short = side == "short"
        t0 = int(self.t5[i])
        t_close = t0 + M5
        o, h, l, c = (float(x[i]) for x in (self.o, self.h, self.l, self.c))
        checks = [_chk("Project found the trade", True, f"{s['setup'].lower()} {side} at {base.time_utc(s['found_t'])} UTC "
                       f"- plan {fp(s['plan_entry'])}, stop {fp(s['plan_stop'])}, target {fp(s['target'])}")]
        hunted = s["phase"] == "sweep"
        checks.append(_chk(f"Manipulation: stop hunt {'below' if not short else 'above'} the range", hunted,
                           (f"traded to {fp(s['sweep'])} through {fp(s['edge'])}" if hunted else
                            f"waiting for price to trade {'below' if not short else 'above'} {fp(s['edge'])} until "
                            f"{base.time_utc(s['until'])} UTC")))
        k = cfg["amd_struct_bars"]
        prev = self.h[max(0, i - k):i] if not short else self.l[max(0, i - k):i]
        lvl = (float(prev.max()) if not short else float(prev.min())) if len(prev) else (h if not short else l)
        back = (c > s["edge"]) if not short else (c < s["edge"])
        broke = (c > o and c > lvl) if not short else (c < o and c < lvl)
        held = s.get("turned") and ((c > o) if not short else (c < o))   # turned earlier, still pushing our way
        turn = hunted and back and (broke or held)
        if hunted and back and broke:
            s["turned"] = True                            # remembered: a later candle may pass the other checks
        checks.append(_chk(f"Distribution: 5m close back inside the range and {'above' if not short else 'below'} the last "
                           f"{k} candles' {'highs' if not short else 'lows'}", turn,
                           f"close {fp(c)} vs {fp(lvl)} and range edge {fp(s['edge'])}"))
        if self.timing is not None:
            key = ("gate", t_close, side, c)
            if key not in self._memo:
                self._memo[key] = self.timing.check(t_close, side, price=c)
            gok, why = self._memo[key]
            checks.append(_chk("Still viable: 15m RSI turning at least as fast as learned", gok,
                               f"{why.get('15m_rsi', '')} · {why.get('mode', '')} mode"))
        else:
            why = {}
        d = self.delta.get(t0)
        if self.use_delta:
            checks.append(_chk(f"Still viable: futures delta {'negative' if short else 'positive'} on this candle",
                               d is not None and (d < 0 if short else d > 0), "no data" if d is None else f"{d:+.1f} {self.coin}"))
        if s["setup"] == "CONTINUATION":
            tr = self.trend(t0)
            checks.append(_chk("Still viable: higher-timeframe trend unchanged", tr == s["trend"],
                               {1: "UP", -1: "DOWN", 0: "unclear"}[tr]))
        ext = s["sweep"] if hunted else (l if not short else h)
        stop = self.widen(i, c, ext + self.sbuf(c) if short else ext - self.sbuf(c), side)
        # its own plain 1:1 (after costs) from this entry and the stop beyond the hunt
        target = P.one_to_one(c, float(stop), side, cfg)
        rr = base.net_rr(c, float(stop), target, cfg)
        good = (stop > c > target) if short else (stop < c < target)
        checks.append(_chk(f"Still viable: reward:risk >= {cfg['min_rr']} after costs (stop beyond the hunt, 1:1 target)",
                           good and rr >= cfg["min_rr"], f"{rr:.2f} - stop {fp(stop)}, target {fp(target)}"))
        ready = all(x["ok"] is True for x in checks)
        sig = None
        if ready:
            reasons = dict(s["reasons"], amd=f"stop hunt to {fp(s['sweep'])} through {fp(s['edge'])}, then the turn",
                           found=f"Project's trade from {base.time_utc(s['found_t'])} UTC",
                           waited=f"{(t_close - s['found_t']) // 60_000} min")
            if s["reentries"]:
                reasons["reentry"] = f"re-entry #{s['reentries']} after a stop-out that was a stop hunt"
            if d is not None:
                reasons["delta"] = round(d, 1)
            reasons.update({k2: v for k2, v in why.items() if k2 in ("mode", "15m_rsi")})
            sig = base.Signal(s["setup"], side, t_close, c, float(stop), target, reasons)
        return checks, ready, sig

    def _follow_trade(self, s, t_close):
        """Where did the trade this setup entered go? (the terminal puts this coin's recent trades in mem["trades"])"""
        tr = next((x for x in self.mem.get("trades", []) if x.get("signal_time") == s["entry_t"]), None)
        if tr is None:
            if t_close - s["entry_t"] > 2 * M5:           # never opened (account full, cooldown, brain said no...)
                s["phase"], s["note"] = "done", "the account didn't take the entry"
            return
        if not tr.get("exit_time"):
            return                                        # still open
        if tr.get("why") != "stop":
            s["phase"], s["note"] = "done", f"trade closed ({tr.get('why')})"
            return
        if s["reentries"] >= self.cfg["amd_max_reentries"]:
            self._block(s["side"], tr["exit_time"], "stopped out again - avoiding this direction", s)
            return
        s["reentries"] += 1
        s["phase"], s["stop_t"], s["edge"] = "stopped", int(tr["exit_time"]), float(tr["stop"])
        s["sweep"], s["sweep_t"], s["beyond"], s["turned"] = None, None, 0, False
        s["note"] = f"stopped at {fp(tr['stop'])} - watching whether that was a stop hunt"

    def evaluate(self, i, commit=True):
        mem = self.mem if commit else copy.deepcopy(self.mem)
        real = self.mem
        self.mem = mem
        self.blocked = []                                 # diagnose() runs this too: report each turned-down setup once
        try:
            found = super().evaluate(i, commit=True)      # Project's own entries (on this bot's copy of the memory)
            t_i = int(self.t5[i])
            t_close = t_i + M5
            last = mem["amd_last_t"]
            start = i if last is None or last > t_i else i + 1 if last == t_i else \
                max(int(np.searchsorted(self.t5, last, side="right")), i - self.cfg["catchup_max"])
            for s in mem["amd"]:
                if s["phase"] == "entered":
                    self._follow_trade(s, t_close)
            for j in range(start, i + 1):
                for s in mem["amd"]:
                    self._walk(s, j)
            mem["amd_last_t"] = t_i
            blocked = {sd for sd, until in mem["amd_block"].items() if until > t_close}
            for sig in found:                             # Project's entry = the trade idea this copy follows
                if sig.side in blocked:
                    self.blocked.append(base.Signal(sig.setup, sig.side, sig.time, sig.entry, sig.stop, sig.target,
                                                    dict(sig.reasons, amd="direction avoided after a real breakdown/stop-out")))
                    continue
                if any(s["side"] == sig.side and s["phase"] in ("acc", "sweep", "entered", "stopped") for s in mem["amd"]):
                    continue                              # already following a trade this way
                mem["amd"].append(self._new_setup(i, sig))
            out, cards = [], []
            for s in mem["amd"]:
                if s["phase"] not in ("acc", "sweep"):
                    continue
                checks, ready, sig = self._judge_amd(i, s)
                cards.append(dict(setup="AMD", side=s["side"], title=f"AMD {s['side']} ({s['setup'].lower()})", checks=checks,
                                  ready=ready and s["side"] not in {x.side for x in out},
                                  note=self.PHASES[s["phase"]] + (f" · {s['note']}" if s["note"] else "")))
                if ready and s["side"] not in blocked and s["side"] not in {x.side for x in out}:
                    out.append(sig)
                    s["phase"], s["entry_t"], s["note"] = "entered", sig.time, ""
            # keep finished setups for an hour (the panel shows why they ended), then forget them
            mem["amd"] = [s for s in mem["amd"] if s["phase"] != "done" or t_close - s.get("done_t", t_close) < H]
            for s in mem["amd"]:
                if s["phase"] == "done":
                    s.setdefault("done_t", t_close)
            # Project's cards: an entry there only starts this bot's wait
            pcards = []
            for cd in self.cards or []:
                if cd.get("ready"):
                    cd = dict(cd, ready=False, note="Project's entry - this copy now waits for the stop hunt and the turn")
                pcards.append(cd)
            self.cards = cards + pcards
            return out
        finally:
            self.mem = real

    def drawings(self, i):
        out = []
        for s in self.mem.get("amd", []):
            if s["phase"] not in ("acc", "sweep", "entered", "stopped"):
                continue
            lab = f"AMD {s['side']}"
            out.append(dict(type="level", price=s["acc_hi"], role="amd", label=f"{lab} range high"))
            out.append(dict(type="level", price=s["acc_lo"], role="amd", label=f"{lab} range low"))
            if s.get("sweep") is not None:
                out.append(dict(type="level", price=s["sweep"], role="amd_hunt", label=f"{lab} stop hunt"))
        return out


# =====================================================================================================================
# 6) Project + Learned Filter: Project's exact entries; the target ideas its brain chooses between
# =====================================================================================================================
class LearnedContext(TrendlineMixin, FloorLevelMixin, P.Context):
    """Project's rules, unchanged. Each signal also carries target ideas (sig.target_options) for the brain:
    the 1h+ swing / session levels, floors and ceilings (15m/1h and 4h/daily) and trendlines (15m/1h/4h) ahead,
    each placed in front of the level and paying lf_target_min_rr..lf_target_max_rr after costs."""

    def _extra(self):
        self._tl_setup()
        self._fc_setup()

    def target_options(self, i, sig):
        cfg, c, side = self.cfg, float(sig.entry), sig.side
        sg = 1 if side == "long" else -1
        cost, tb, t = base.round_trip_cost(c, cfg), self.tbuf(c), int(sig.time)
        cands = {}
        highs, lows = self.levels_at(i)
        cands["level"] = [(p, nm) for p, nm in (highs if side == "long" else lows) if not nm.startswith("15m")]
        role = "ceiling" if side == "long" else "floor"
        cands["htf floor"] = [(x["price"], f"{x['tfs']} {role}") for x in self.floors_ceilings(t)]
        cands["ltf floor"] = [(x["price"], f"{x['tfs']} {role}") for x in self.floors_ceilings(t, cfg["fc_target_tfs"])]
        lines, _ = self.trendlines(t)
        cands["line"] = [(x["p1"] + x["slope"] * (t - x["t1"]), f"{x['tf']} {x['kind']} trendline") for x in lines]
        out = []
        for group in cands.values():                      # the nearest few ideas of each kind
            ahead = sorted(((p - sg * tb, nm) for p, nm in group if (p - c) * sg > 2 * cost + tb), key=lambda x: abs(x[0] - c))
            for tp, nm in ahead[:cfg["lf_target_per_kind"]]:
                rr = base.net_rr(c, float(sig.stop), tp, cfg)
                if cfg["lf_target_min_rr"] <= rr <= cfg["lf_target_max_rr"]:
                    out.append((float(tp), f"{nm} {fp(tp + sg * tb)}"))
        return out

    def evaluate(self, i, commit=True):
        sigs = super().evaluate(i, commit)
        for sig in sigs:                                  # extra information only: the decisions are Project's
            try:
                sig.target_options = self.target_options(i, sig)
            except Exception:
                sig.target_options = []
        return sigs


def amd_waiting(mem):
    """Project's watches plus the setups the AMD copy is following (for 'looking for an entry')."""
    out = P.waiting_summary(mem)
    for s in (mem or {}).get("amd", []):
        if s["phase"] in ("acc", "sweep", "stopped"):
            out.append(dict(kind="AMD", side=s["side"], origin=f"{s['setup'].lower()} - {AMDContext.PHASES[s['phase']]}",
                            since=s["found_t"], until=s["until"] if s["phase"] == "acc" else
                            (s["sweep_t"] or s.get("stop_t", s["found_t"])) + AMD["amd_dist_bars"] * M5,
                            active=s["phase"] == "sweep", phase=s["phase"]))
    return out


# =====================================================================================================================
# the rule sets, in the shape terminal.py expects (like a module: Context, SETUPS, ...)
# =====================================================================================================================
def _rules(name, Context, cfg, **hooks):
    return types.SimpleNamespace(NAME=name, Context=Context, CONFIG=cfg, SETUPS=P.SETUPS, USES_MEMORY=True,
                                 CHECKLIST_HAS_GATE=True, waiting_summary=P.waiting_summary, **hooks)


SMART = _rules("Project + Smart Exits", P.Context, dict(P.CONFIG, **COPY_RULES) | dict(**SMART_EXITS), manage_candle=se_manage_candle)
BE = _rules("Project + Breakeven", P.Context, dict(P.CONFIG, **COPY_RULES) | dict(**BREAKEVEN),
            manage_candle=be_manage_candle, manage_price=be_manage_price)
TREND = _rules("Project + Trendlines", TrendlineContext, dict(P.CONFIG, **COPY_RULES) | dict(**TRENDLINES))
FLOOR = _rules("Project + Floors/Ceilings", FloorsContext, dict(P.CONFIG, **COPY_RULES) | dict(**FLOORS))
# Project's exact rules; its brain (trade_brain.LearnedFilter, set up in terminal.make_bots) decides whether, where and
# how to enter and exit from memory of past taken and skipped setups.
LEARN = _rules("Project + Learned Filter", LearnedContext, dict(P.CONFIG, **COPY_RULES) | dict(**TRENDLINES, **FLOORS, **LEARNED_FILTER))
AMDR = _rules("Project + AMD", AMDContext, dict(P.CONFIG, **COPY_RULES) | dict(**AMD), SEES_TRADES=True)
AMDR.waiting_summary = amd_waiting

# key, rules, saved account file, one-line description (journal), short tag on the chart
CLONES = [
    ("b4", SMART, "project_smart_exits_account.json",
     "Project entries · moves stop/target with 15m RSI, 1h/4h closes, delta and liquidity levels", "SMART"),
    ("b5", BE, "project_breakeven_account.json",
     f"Project entries · stop to breakeven at +{BREAKEVEN['be_trigger_r']:g}R", "BE"),
    ("b6", TREND, "project_trendlines_account.json",
     "Project entries + a 1h/4h trendline bounce or breakout must back the trade", "TREND"),
    ("b7", FLOOR, "project_floors_account.json",
     "Project entries, but only after a reaction at a 4h/daily floor or ceiling", "FLOOR"),
    ("b8", LEARN, "project_learned_filter_account.json",
     "Project entries · a learned filter uses past taken + skipped setups to decide whether, where and how to enter and exit", "LEARN"),
    ("b9", AMDR, "project_amd_account.json",
     "Project's trade, entered only after a stop hunt (manipulation) and the turn (distribution) · re-enters once after a hunted stop", "AMD"),
]
