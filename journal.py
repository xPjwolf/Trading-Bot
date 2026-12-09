"""
journal.py - the Trade Journal page for the terminal (open http://127.0.0.1:8765/journal, or the "Trade journal"
button in the terminal's top bar).

For every paper trade it shows why the bot entered, why it exited, how price moved while the trade was open
(best and worst point, how fast), what happened right after, and a plain-language list of what went right and
what went wrong. That list comes from fixed rules (below), not guesswork, so the same trade always gets the
same notes.
"""

import hashlib
import json
import math

import numpy as np

from coins import fp
import pandas as pd

M1, M5, M15, H = 60_000, 300_000, 900_000, 3_600_000

LABELS = {  # friendlier names for the reasons the bots attach to each trade
    "gap": "Fair value gap", "wall": "Order-book wall", "delta": "Futures delta (BTC)", "trend": "Higher-timeframe trend",
    "level": "Liquidity level swept", "rsi": "RSI(14) 5m", "vwap": "VWAP", "band": "Band touched", "stretch": "Stretch from VWAP",
    "mode": "RSI-timing mode", "session": "Session", "range": "Range box", "range_factor": "Range-mode requirement",
    "15m_rsi": "15m RSI turn", "waited": "Waited for the entry", "setup_price": "Price when the setup appeared", "gate": "Gate note",
    "kind": "Trade type", "origin": "Reacted at", "correction": "Correction",
    "trendline": "Trendline", "trendline_cap": "Target vs trendline", "htf_level": "Higher-timeframe level",
}
EXITS = {"target": "Hit the profit target", "stop": "Hit the stop loss", "time": "Closed on the time limit",
         "end of data": "Closed at the end of the data", "managed exit": "Closed early by its trade management",
         "moved stop": "Hit its moved stop"}


def _wilder_atr(df):
    h, l, c = (df[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    pc = np.roll(c, 1)
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    if len(tr):
        tr[0] = h[0] - l[0]
    return pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()


def trade_id(x):
    return f"{int(x['entry_time'])}-{x['setup']}-{x['side']}"


def pick_candles(c1, c5, c15, start, end, now):
    """Finest candles that cover the window: 1m if available (7 days kept) and the window is short, else 5m, else 15m."""
    span = end - start
    for df, ms, max_span in ((c1, M1, 10 * H), (c5, M5, 4 * 24 * H), (c15, M15, 10 ** 15)):
        if df is not None and len(df) and int(df["timestamp"].iloc[0]) <= start and span <= max_span:
            return df, ms
    for df, ms in ((c5, M5), (c15, M15), (c1, M1)):
        if df is not None and len(df):
            return df, ms
    return None, M5


def analyze(t, c1, c5, c15, cfg, now, live_price=None):
    """Everything the detail view needs for one trade (closed, or still open)."""
    long = t["side"] == "long"
    sgn = 1 if long else -1
    # bots that move stops/targets keep the planned ones in orig_stop/orig_target - R is judged against the plan
    entry, stop, target = float(t["entry"]), float(t.get("orig_stop", t["stop"])), float(t.get("orig_target", t["target"]))
    moved = bool(t.get("mgmt"))
    risk = abs(entry - stop) or 1e-9
    is_open = "exit_time" not in t
    t_in = int(t["entry_time"])
    t_out = int(t["exit_time"]) if not is_open else now
    dur = max(t_out - t_in, M1)
    pre = max(min(dur, 6 * H), 45 * M1)
    post = 0 if is_open else max(min(dur, 4 * H), 60 * M1)
    df, tf_ms = pick_candles(c1, c5, c15, t_in - pre, t_out + post, now)
    out = dict(id=trade_id(t), open=is_open, tf={M1: "1m", M5: "5m", M15: "15m"}[tf_ms], duration_min=round(dur / M1),
               risk_per_btc=risk, candles=[], right=[], wrong=[], timeline=[], numbers={})
    if df is None:
        out["verdict"] = "No candle data for this trade's time window."
        return out
    win = df[(df["timestamp"] >= t_in - pre - tf_ms) & (df["timestamp"] <= t_out + post)]
    out["candles"] = win[["timestamp", "open", "high", "low", "close"]].values.tolist()
    during = df[(df["timestamp"] + tf_ms > t_in) & (df["timestamp"] <= t_out)]
    if during.empty:
        during = win.tail(1)
    fav = (during["high"] if long else during["low"]).to_numpy(dtype=float)
    adv = (during["low"] if long else during["high"]).to_numpy(dtype=float)
    ts = during["timestamp"].to_numpy(dtype=np.int64)
    stop_d, tgt_d = risk, abs(target - entry) or 1e-9
    mv_fav, mv_adv = (fav - entry) * sgn, (entry - adv) * sgn          # $ per BTC in favour / against
    k_mfe, k_mae = int(np.argmax(mv_fav)), int(np.argmax(mv_adv))
    best_mv, worst_mv = max(0.0, float(mv_fav[k_mfe])), max(0.0, float(mv_adv[k_mae]))
    t_mfe, t_mae = max(int(ts[k_mfe]), t_in), max(int(ts[k_mae]), t_in)
    # R you'd have banked closing at a price, AFTER fees and slippage - same units as the trade's result
    qty = float(t.get("qty") or 0)
    risk_usd = float(t.get("risk_usd", 0.0)) or None
    fee_p, slip_p = cfg.get("fee_pct", 0.0) / 100, cfg.get("slippage_pct", 0.0) / 100
    entry_fee = entry * qty * fee_p

    def r_at(price):
        if not (qty and risk_usd):
            return (price - entry) * sgn / risk
        return ((price - entry) * sgn * qty - entry_fee - price * qty * (fee_p + slip_p)) / risk_usd
    best_p, worst_p = entry + sgn * best_mv, entry - sgn * worst_mv
    mfe, mae = r_at(best_p), r_at(worst_p)
    hit_half = next((int(ts[j]) for j in range(len(fav)) if r_at(float(fav[j])) >= 0.5), None)
    atr = None
    if c5 is not None and len(c5):
        hist = c5[c5["timestamp"] < t_in].tail(300)
        if len(hist) > 20:
            atr = float(_wilder_atr(hist)[-1])
    stop_atr = risk / atr if atr else None
    planned = float(t.get("planned_rr") or abs(target - entry) / risk)
    r = float(t.get("r", 0.0)) if not is_open else None
    fees = float(t.get("fees", 0.0))
    after = df[(df["timestamp"] > t_out) & (df["timestamp"] <= t_out + post)] if not is_open else df.iloc[0:0]
    out.update(mfe_r=mfe, mae_r=mae, mfe_time=t_mfe, mae_time=t_mae, mfe_price=best_p, mae_price=worst_p,
               atr=atr, stop_atr=stop_atr, planned_rr=planned, best_move=best_mv, worst_move=worst_mv)
    right, wrong = out["right"], out["wrong"]
    why = t.get("why")
    if why == "stop" and moved and abs(float(t["stop"]) - stop) > 1e-9:
        why = "moved stop"                                # a stop the bot had moved (breakeven / trailed) - not the plan
        right.append(f"Its trade management had moved the stop to ${fp(float(t['stop']))} (planned ${fp(stop)}), "
                     f"so it closed at {r:+.2f}R instead of the full planned loss." if r is not None and r > -0.9 else
                     f"The stop had been tightened to ${fp(float(t['stop']))} (planned ${fp(stop)}).")
    mins = lambda a, b: f"{max(0, round((b - a) / M1))} min"
    pct = lambda x: f"{x * 100:.0f}%"

    # ---------- what went right ----------
    if why == "target":
        right.append(f"Reached the planned target (${fp(tgt_d)} from entry).")
    if not is_open and (r or 0) > 0 and worst_mv < 0.3 * stop_d:
        right.append(f"Clean entry: price never got more than {pct(worst_mv / stop_d)} of the way to the stop.")
    if hit_half is not None and hit_half - t_in <= 15 * M1:
        right.append(f"Good timing: it was worth +0.5R (after costs) within {mins(t_in, hit_half)}.")
    if why == "stop":
        right.append(f"The loss stayed at the planned size ({r:+.2f}R including costs) - the stop did its job.")
    if why == "time" and (r or 0) > 0:
        right.append("Closed in profit on the time limit.")
    if stop_atr is not None and stop_atr >= 1.5 and why != "stop":
        right.append(f"Stop had room to breathe ({stop_atr:.1f}x the average 5m candle range).")

    # ---------- what went wrong ----------
    if why == "stop":
        if mfe >= 1.0:
            wrong.append(f"It was worth +{mfe:.1f}R (after costs) before reversing all the way to the stop. Moving the stop to "
                         f"break-even once a trade reaches +1R would have turned this into a scratch.")
        elif mfe >= 0.4:
            wrong.append(f"It got to +{mfe:.1f}R (after costs) but never far enough to protect, then reversed to the stop.")
        elif best_mv < 0.25 * stop_d:
            wrong.append(f"It went against the trade almost straight away (best point only ${fp(best_mv)} in your favour, "
                         f"{pct(best_mv / stop_d)} of the stop distance): the setup read was wrong here, not the trade management.")
        else:
            wrong.append(f"It moved ${fp(best_mv)} your way ({pct(best_mv / tgt_d)} of the way to the target) but not enough to "
                         f"cover costs, then reversed to the stop.")
        if dur <= 15 * M1:
            note = f"Stopped out after only {mins(t_in, t_out)}."
            if stop_atr is not None and stop_atr < 1.5:
                note += f" The stop was {stop_atr:.1f}x the average 5m candle range away - close enough for normal noise to reach."
            wrong.append(note)
    if why == "time":
        if best_mv < 0.3 * tgt_d:
            wrong.append(f"Price went nowhere for {cfg.get('max_hold_h', '?')}h (best point {pct(best_mv / tgt_d)} of the way to the "
                         f"target): the expected move never came.")
        else:
            wrong.append(f"Ran out of time after getting {pct(best_mv / tgt_d)} of the way to the target - the target may be too "
                         f"far for the time allowed.")
    if why == "target" and worst_mv >= 0.7 * stop_d:
        wrong.append(f"It nearly stopped out first (price got {pct(worst_mv / stop_d)} of the way to the stop before working) - "
                     f"the entry was early.")
    if risk_usd and not is_open and fees / risk_usd >= 0.25:
        wrong.append(f"Fees and slippage cost ${fees:,.2f} ({fees / risk_usd * 100:.0f}% of the amount risked) - small moves "
                     f"get eaten by costs.")
    if not after.empty:
        a_mv = ((after["high"] if long else after["low"]).to_numpy(dtype=float) - entry) * sgn
        a_ts = after["timestamp"].to_numpy(dtype=np.int64)
        if why == "stop":
            k = next((j for j in range(len(a_mv)) if a_mv[j] >= tgt_d), None)
            if k is not None:
                wrong.append(f"After the stop, price went on to reach the original target within {mins(t_out, int(a_ts[k]))}: "
                             f"right idea, but the stop was too tight or the entry too early.")
        elif why == "target":
            extra = float(a_mv.max()) - tgt_d
            if extra >= stop_d:
                wrong.append(f"Price kept going another ${fp(extra)} past the target in the next {mins(t_out, int(a_ts[-1]))} "
                             f"(more than the whole stop distance) - the target may be conservative.")
            elif extra < 0.3 * stop_d:
                right.append("Good exit: price didn't go meaningfully further after the target.")
    if t.get("reasons", {}).get("waited"):
        rs = t["reasons"]
        sp = rs.get("setup_price")
        if sp:
            diff = (sp - entry) * sgn
            (right if diff > 0 else wrong).append(
                f"It waited {rs['waited']} after the setup appeared and entered ${fp(abs(diff))} {'better' if diff > 0 else 'worse'} "
                f"than the price when the setup appeared.")
    if not right:
        right.append("Nothing stood out as clearly good on this one.")
    if not wrong:
        wrong.append("Nothing stood out as clearly wrong on this one.")

    # ---------- verdict ----------
    if is_open:
        cur = r_at(live_price) if live_price else None
        out["verdict"] = (f"Open for {mins(t_in, now)}" + (f", currently {cur:+.2f}R" if cur is not None else "") +
                          f". Best so far +{mfe:.2f}R, worst {mae:.2f}R.")
        out["current_r"] = cur
    elif why == "target":
        out["verdict"] = f"Winner: target hit after {mins(t_in, t_out)} for {r:+.2f}R."
    elif why == "moved stop":
        out["verdict"] = (f"{'Winner' if r > 0 else 'Loser' if r < 0 else 'Flat'}: hit its moved stop after {mins(t_in, t_out)} "
                          f"for {r:+.2f}R" + (f" - it had been up +{mfe:.1f}R first." if mfe >= 1 else "."))
    elif why == "stop":
        out["verdict"] = (f"Loser: stopped after {mins(t_in, t_out)} for {r:+.2f}R" +
                          (f" - it had been up +{mfe:.1f}R first." if mfe >= 1 else "."))
    else:
        out["verdict"] = f"Closed on {'the time limit' if why == 'time' else why} after {mins(t_in, t_out)} for {r:+.2f}R."

    # ---------- timeline ----------
    tl = out["timeline"]
    if t.get("signal_time") and abs(int(t["signal_time"]) - t_in) > 30_000:
        tl.append(dict(t=int(t["signal_time"]), what="Setup confirmed (5m candle closed)"))
    tl.append(dict(t=t_in, what=f"Entered {t['side']} at ${fp(entry)}"))
    if best_mv > 0.05 * stop_d:
        tl.append(dict(t=t_mfe, what=f"Best point: ${fp(best_p)} (worth {mfe:+.2f}R after costs)"))
    if worst_mv > 0.05 * stop_d:
        tl.append(dict(t=t_mae, what=f"Worst point: ${fp(worst_p)} (worth {mae:+.2f}R after costs)"))
    for m in t.get("mgmt") or []:
        tl.append(dict(t=int(m["t"]), what=f"Adjusted: {m['what']}"))
    if not is_open:
        tl.append(dict(t=t_out, what=f"{EXITS.get(why, why)} at ${fp(float(t['exit']))} ({r:+.2f}R, ${float(t['pnl']):+,.2f})"))
    tl.sort(key=lambda x: x["t"])

    # ---------- numbers ----------
    out["numbers"] = dict(entry=entry, stop=stop, target=target, exit=None if is_open else float(t["exit"]),
                          size_btc=qty, risk_usd=risk_usd, fees=fees, planned_rr=planned,
                          pnl=None if is_open else float(t["pnl"]), r=r)
    out["entry_reasons"] = [dict(label=LABELS.get(k, k), value=v) for k, v in (t.get("reasons") or {}).items()]
    out["exit_reason"] = "Still open" if is_open else EXITS.get(why, why)
    if why == "moved stop":
        out["exit_reason"] = f"Hit its moved stop ${fp(float(t['stop']))} (planned ${fp(stop)})"
    if not is_open and t.get("exit_note"):
        out["exit_reason"] += f" - {t['exit_note']}"
    out["adjustments"] = len(t.get("mgmt") or [])
    return out


def bot_summary(key, name, strat_name, book, cfg, events=None):
    """Header numbers + per-setup table + equity curve for one bot."""
    closed = book.closed
    st = book.stats()
    by = {}
    for x in closed:
        g = by.setdefault(x["setup"], dict(trades=0, wins=0, pnl=0.0, r=0.0))
        g["trades"] += 1
        g["wins"] += x["pnl"] > 0
        g["pnl"] += x["pnl"]
        g["r"] += x["r"]
    for g in by.values():
        g["win_rate"] = g["wins"] / g["trades"] * 100 if g["trades"] else 0
        g["avg_r"] = g["r"] / g["trades"] if g["trades"] else 0
    curve = [[closed[0]["entry_time"] if closed else None, book.start]] + [[x["exit_time"], x["equity_after"]] for x in closed]
    trades = [dict({k: v for k, v in x.items() if k != "reasons"}, id=trade_id(x), reasons=x.get("reasons", {}),
                   coin=x.get("coin") or "BTC") for x in closed]
    return dict(key=key, name=name, strat=strat_name, equity=book.equity, start=book.start, stats=st, by_setup=by,
                by_coin=st.get("by_coin", {}), curve=[c for c in curve if c[0] is not None], trades=trades,
                open=[dict(x, id=trade_id(x), coin=x.get("coin") or "BTC") for x in book.open],
                risk_pct=cfg["risk_pct"], max_hold_h=cfg["max_hold_h"], max_open=cfg["max_open"],
                events=list(events or [])[-150:])


# =====================================================================================================================
# The bot dashboard: comparisons between bots (all worked out here so the page only draws them, and tests can check them)
# =====================================================================================================================
PAIR_TOL = 15 * M1                 # a copy's trade counts as "the same trade" as Project's if its setup fired within 15 min
JUDGE_MIN, SOLID_MIN = 30, 100     # closed trades before a result is worth reading / is a solid sample
EXIT_KINDS = [("target", "Hit the target"), ("stop", "Hit the stop (full loss)"),
              ("moved stop", "Hit a moved stop (breakeven / trailed)"), ("managed exit", "Closed early by its trade management"),
              ("time", "Closed on the time limit"), ("other", "Other")]
SKIP_KINDS = [("max_open", "Account already had its maximum trades open"), ("same", "Already in that same trade"),
              ("cooldown", "Cooldown after a recent trade"), ("exposure", "Account exposure cap (10x equity)"),
              ("rr", "Reward:risk got too poor at the fill price"), ("moved", "Price moved past the stop or target before it could fill"),
              ("no_price", "No live price at the time"), ("blocked", "Turned down by a gate"),
              ("brain", "Skipped by the bot's brain (memory says this kind of setup loses)"),
              ("unfilled", "Waited for a better entry that never came (Learned Filter)"), ("other", "Other")]


def coin_of(x):
    return x.get("coin") or "BTC"


def rules_fingerprint(cfg):
    """Short code for a bot's settings: changes whenever any number in its CONFIG / tuning block changes."""
    txt = json.dumps(cfg, sort_keys=True, default=str)
    return hashlib.sha1(txt.encode()).hexdigest()[:6]


def skip_kind(text):
    """Group the plain-language reason a signal wasn't taken (terminal.why_not / Book.reject) into one bucket."""
    s = (text or "").lower()
    for key, words in (("brain", ("the brain:",)), ("max_open", ("trades open (max",)), ("same", ("already in a",)), ("cooldown", ("cooldown",)),
                       ("exposure", ("exposure cap",)), ("rr", ("reward:risk",)), ("moved", ("already moved past",)),
                       ("no_price", ("no live price",)), ("blocked", ("gate",))):
        if any(w in s for w in words):
            return key
    return "other"


def exit_kind(t):
    """How a closed trade ended - a stop the bot had moved (breakeven/trailed) is told apart from the planned stop."""
    why = t.get("why")
    if why == "stop" and t.get("mgmt") and abs(float(t["stop"]) - float(t.get("orig_stop", t["stop"]))) > 1e-9:
        return "moved stop"
    return why if why in ("target", "stop", "managed exit", "time") else "other"


def confidence(rs):
    """Average R with a rough 95% range, and a plain verdict on whether there are enough trades to read anything into it."""
    n = len(rs)
    if not n:
        return dict(n=0, avg=None, lo=None, hi=None, label="no trades yet", level="none")
    avg = sum(rs) / n
    sd = math.sqrt(sum((r - avg) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    half = 1.96 * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (avg - half, avg + half) if half is not None else (None, None)
    if n < JUDGE_MIN:
        label, level = f"too early to judge ({n} of {JUDGE_MIN} trades)", "early"
    elif lo is not None and lo > 0:
        label, level = "making money per trade, beyond normal luck", "good"
    elif hi is not None and hi < 0:
        label, level = "losing money per trade, beyond normal luck", "bad"
    else:
        label, level = "can't yet tell apart from break-even", "unclear"
    if n >= JUDGE_MIN and n < SOLID_MIN:
        label += " · early read"
    return dict(n=n, avg=avg, lo=lo, hi=hi, label=label, level=level)


def summarize(trades, start):
    """Headline numbers for a list of closed trades (one coin or all of them)."""
    wins = [x for x in trades if x["pnl"] > 0]
    gw = sum(x["pnl"] for x in wins)
    gl = -sum(x["pnl"] for x in trades if x["pnl"] <= 0)
    eq, peak, mdd = start, start, 0.0
    for x in sorted(trades, key=lambda z: z["exit_time"]):
        eq += x["pnl"]
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak * 100 if peak else 0.0)
    pnl = sum(x["pnl"] for x in trades)
    rs = [float(x.get("r", 0.0)) for x in trades]
    return dict(trades=len(trades), wins=len(wins), win_rate=len(wins) / len(trades) * 100 if trades else 0.0, pnl=pnl,
                return_pct=pnl / start * 100 if start else 0.0, avg_r=sum(rs) / len(rs) if rs else 0.0,
                profit_factor=gw / gl if gl else (float("inf") if gw else 0.0), max_drawdown_pct=mdd,
                confidence=confidence(rs))


def exit_table(trades):
    """One row per way a trade can end: how often, how it did."""
    rows = []
    for key, label in EXIT_KINDS:
        g = [x for x in trades if exit_kind(x) == key]
        if not g:
            continue
        rows.append(dict(kind=key, label=label, trades=len(g), share=len(g) / len(trades) * 100,
                         win_rate=sum(x["pnl"] > 0 for x in g) / len(g) * 100, avg_r=sum(x["r"] for x in g) / len(g),
                         pnl=sum(x["pnl"] for x in g)))
    return rows


def _open_at(trades, t):
    return sum(1 for x in trades if x["entry_time"] <= t < x.get("exit_time", float("inf")))


def pair_trades(control, other, max_open=4, tol=PAIR_TOL):
    """Match a copy's trades to the control bot's: same coin, same direction, setup firing within `tol`.
    control / other: closed + open trades. Returns the three groups and their numbers (closed trades only)."""
    key = lambda x: int(x.get("signal_time") or x["entry_time"])
    pool = sorted(control, key=key)
    used, both, other_only = set(), [], []
    for o in sorted(other, key=key):
        best, gap = None, None
        for j, c in enumerate(pool):
            if j in used or coin_of(c) != coin_of(o) or c["side"] != o["side"]:
                continue
            g = abs(key(c) - key(o))
            if g <= tol and (gap is None or g < gap):
                best, gap = j, g
        if best is None:
            full = _open_at(control, o["entry_time"]) >= max_open
            other_only.append(dict(t=o, why="the control bot already had its maximum trades open" if full
                                   else "the control bot's rules didn't take this one"))
        else:
            used.add(best)
            both.append(dict(c=pool[best], o=o))
    control_only = []
    for j, c in enumerate(pool):
        if j in used:
            continue
        full = _open_at(other, c["entry_time"]) >= max_open
        control_only.append(dict(t=c, why="this bot already had its maximum trades open" if full
                                 else "this bot's extra rule turned it down (or it fired at a different time)"))
    closed = lambda x: "exit_time" in x
    pb = [p for p in both if closed(p["c"]) and closed(p["o"])]
    diffs = [p["o"]["r"] - p["c"]["r"] for p in pb]
    co = [p["t"]["r"] for p in control_only if closed(p["t"])]
    oo = [p["t"]["r"] for p in other_only if closed(p["t"])]
    avg = lambda v: sum(v) / len(v) if v else None
    summary = dict(
        both=dict(n=len(both), closed=len(pb), control_avg=avg([p["c"]["r"] for p in pb]), other_avg=avg([p["o"]["r"] for p in pb]),
                  diff=confidence(diffs), better=sum(d > 0.01 for d in diffs), worse=sum(d < -0.01 for d in diffs),
                  same=sum(abs(d) <= 0.01 for d in diffs), diff_pnl=sum(p["o"]["pnl"] - p["c"]["pnl"] for p in pb)),
        control_only=dict(n=len(control_only), closed=len(co), avg=avg(co), total_r=sum(co),
                          winners=sum(r > 0 for r in co), losers=sum(r <= 0 for r in co)),
        other_only=dict(n=len(other_only), closed=len(oo), avg=avg(oo), total_r=sum(oo),
                        winners=sum(r > 0 for r in oo), losers=sum(r <= 0 for r in oo)))
    return dict(both=both, control_only=control_only, other_only=other_only, summary=summary)


def _row(x):
    """The few fields the side-by-side tables need for one trade."""
    if x is None:
        return None
    return dict(id=trade_id(x), coin=coin_of(x), setup=x["setup"], side=x["side"], entry_time=x["entry_time"],
                exit_time=x.get("exit_time"), entry=x["entry"], r=x.get("r"), pnl=x.get("pnl"),
                exit=exit_kind(x) if "exit_time" in x else "open", moves=len(x.get("mgmt") or []))


def side_by_side(control, other, max_open=4, rows=150):
    p = pair_trades(control, other, max_open)
    when = lambda r: -int(r.get("exit_time") or r["entry_time"])
    both = sorted([dict(c=_row(x["c"]), o=_row(x["o"])) for x in p["both"]], key=lambda r: when(r["c"]))
    co = sorted([dict(_row(x["t"]), why=x["why"]) for x in p["control_only"]], key=when)
    oo = sorted([dict(_row(x["t"]), why=x["why"]) for x in p["other_only"]], key=when)
    return dict(summary=p["summary"], both=both[:rows], control_only=co[:rows], other_only=oo[:rows])


def funnel_view(funnel, coin=None):
    """What happened to every setup a bot found (counted since `since`)."""
    if not funnel:
        return None
    tot = dict(found=0, taken=0, missed=0, skips={})
    for c, f in (funnel.get("coins") or {}).items():
        if coin and c != coin:
            continue
        tot["found"] += f.get("found", 0)
        tot["taken"] += f.get("taken", 0)
        tot["missed"] += f.get("missed", 0)
        for k, v in (f.get("skips") or {}).items():
            tot["skips"][k] = tot["skips"].get(k, 0) + v
    names = dict(SKIP_KINDS)
    tot["skip_rows"] = [dict(kind=k, label=names[k], n=tot["skips"][k]) for k, _ in SKIP_KINDS if tot["skips"].get(k)]
    tot["since"] = funnel.get("since")
    return tot


def version_table(trades, versions, current):
    """Results under each version of a bot's settings, newest first. Trades from before tracking began are grouped."""
    rows = []
    for v, first in sorted((versions or {}).items(), key=lambda kv: -kv[1]):
        g = [x for x in trades if x.get("rules_ver") == v]
        rows.append(dict(ver=v, first_seen=first, current=v == current, trades=len(g),
                         win_rate=sum(x["pnl"] > 0 for x in g) / len(g) * 100 if g else None,
                         avg_r=sum(x["r"] for x in g) / len(g) if g else None, pnl=sum(x["pnl"] for x in g)))
    old = [x for x in trades if not x.get("rules_ver")]
    if old:
        rows.append(dict(ver=None, first_seen=None, current=False, trades=len(old),
                         win_rate=sum(x["pnl"] > 0 for x in old) / len(old) * 100,
                         avg_r=sum(x["r"] for x in old) / len(old), pnl=sum(x["pnl"] for x in old)))
    return rows


# ---------------- Patterns: which conditions win (taken trades + what skipped setups WOULD have done) ----------------

PATTERN_MIN = 30                   # trades in a group before it gets a verdict
PATTERN_Z = 2.58                   # 99% range, stricter than usual: many groups are checked at once, so luck shows up somewhere


def _cuts(edges, names):
    """Bucket a number by edges: _cuts([30, 45], ['a', 'b', 'c']) -> a below 30, b 30-45, c 45 and up."""
    def f(v):
        if v is None:
            return None
        for e, n in zip(edges, names):
            if v < e:
                return n
        return names[-1]
    f.order = names
    return f


def _cats(names=None):
    def f(v):
        return None if v is None else str(v)
    f.order = names
    return f


SESS = _cuts([7, 13, 21], ["Asia (0-7 UTC)", "London (7-13 UTC)", "New York (13-21 UTC)", "Late US (21-24 UTC)"])
PATTERN_FEATURES = [
    # key, title, what it means, bucketer (returns the group's name, or None to leave the trade out)
    ("coin", "Coin", "which coin", _cats(["BTC", "ETH", "SOL", "ZEC"])),
    ("setup", "Setup", "which kind of setup", _cats()),
    ("side", "Direction", "long or short", _cats(["long", "short"])),
    ("hour_utc", "Session", "time of day the setup appeared", SESS),
    ("weekend", "Weekday or weekend", "", lambda v: None if v is None else ("weekend" if v else "weekday")),
    ("trend", "Higher-timeframe trend", "the 4h/1h trend compared with the trade's direction",
     _cats(["with", "against", "unclear"])),
    ("level", "Where the reaction happened", "the kind of level or zone price reacted at", _cats()),
    ("mode", "Market mode", "the RSI timing's range/trending read", _cats(["trending", "range"])),
    ("delta_strength", "Futures delta strength", "this candle's buy-minus-sell, compared with a typical candle (+ = agreeing with the trade)",
     _cuts([0, 0.5, 1.5], ["against the trade", "weak (0-0.5x typical)", "normal (0.5-1.5x)", "strong (1.5x+)"])),
    ("rsi15_margin", "How fast the 15m RSI turned", "compared with the learned speed it needed (1x = just enough)",
     _cuts([1.25, 2], ["just enough (1-1.25x)", "faster (1.25-2x)", "much faster (2x+)"])),
    ("rsi15_extreme", "How stretched the 15m RSI was", "how far RSI had gone against the trade before turning",
     _cuts([60, 70, 80], ["mild (under 60)", "60-70", "70-80", "extreme (80+)"])),
    ("rsi5_against", "5m RSI at entry", "flipped for shorts: low = stretched against the trade",
     _cuts([30, 45, 55, 70], ["under 30", "30-45", "45-55", "55-70", "70+"])),
    ("move_1h_atr1h", "Move in the hour before", "price move over the last hour in 1h ATRs (+ = already going the trade's way)",
     _cuts([-1, 0, 1], ["sharp move against (< -1)", "against (-1 to 0)", "with (0 to 1)", "sharp move with (> 1)"])),
    ("stop_atr1h", "Stop distance", "entry to stop, in 1h ATRs", _cuts([0.5, 1, 2], ["tight (< 0.5)", "0.5-1", "1-2", "wide (2+)"])),
    ("rr", "Planned reward:risk", "after costs", _cuts([1.75, 2, 3], ["1.5-1.75", "1.75-2", "2-3", "3+"])),
    ("volume_ratio", "Volume on the entry candle", "compared with the 20 candles before",
     _cuts([0.7, 1.5, 3], ["quiet (< 0.7x)", "normal (0.7-1.5x)", "busy (1.5-3x)", "spike (3x+)"])),
    ("volatility", "Volatility", "5m ATR compared with its past day",
     _cuts([0.8, 1.25], ["calm (< 0.8x)", "normal (0.8-1.25x)", "wild (1.25x+)"])),
    ("candle_body", "Entry candle", "how much of the candle moved in the trade's direction",
     _cuts([0.3, 0.6], ["small body (< 30%)", "medium (30-60%)", "strong (60%+)"])),
    ("funding_side", "Funding", "+ = traders on the trade's side are paying",
     _cuts([0, 0.01], ["trade's side is paid", "small (0-0.01%)", "trade's side pays (0.01%+)"])),
    ("waited_min", "Wait before entry", "minutes from the reaction to the entry",
     _cuts([15, 45, 120], ["under 15 min", "15-45 min", "45 min-2h", "2h+"])),
]


def pattern_rows(closed, shadows, coin=None):
    """One row per finished outcome: real trades that carry a snapshot, plus finished shadow trades."""
    rows = []
    for x in closed:
        if x.get("features") is None or (coin and coin_of(x) != coin):
            continue
        rows.append(dict(f=x["features"], r=float(x.get("r", 0.0)), t=int(x.get("signal_time") or x["entry_time"]),
                         shadow=False, coin=coin_of(x), setup=x["setup"], side=x["side"]))
    for x in shadows or []:                           # taken trades are in `closed` already (with their real result)
        if x.get("r") is None or x.get("skip_kind") == "taken" or (coin and coin_of(x) != coin):
            continue
        rows.append(dict(f=x.get("features") or {}, r=float(x["r"]), t=int(x["time"]), shadow=True, coin=coin_of(x),
                         setup=x["setup"], side=x["side"], skip_kind=x.get("skip_kind")))
    rows.sort(key=lambda z: z["t"])
    return rows


def _group_stats(g, split_t):
    n = len(g)
    rs = [z["r"] for z in g]
    avg = sum(rs) / n
    sd = math.sqrt(sum((r - avg) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    half = PATTERN_Z * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (avg - half, avg + half) if half is not None else (None, None)
    old = [z["r"] for z in g if z["t"] < split_t]
    new = [z["r"] for z in g if z["t"] >= split_t]
    o_avg = sum(old) / len(old) if old else None
    n_avg = sum(new) / len(new) if new else None
    if n < PATTERN_MIN:
        verdict, label = "few", f"too few to tell ({n} of {PATTERN_MIN})"
    elif lo is not None and lo > 0:
        verdict, label = "take", "wins beyond luck"
    elif hi is not None and hi < 0:
        verdict, label = "avoid", "loses beyond luck"
    else:
        verdict, label = "unclear", "can't tell from break-even yet"
    if verdict in ("take", "avoid"):                      # must hold in the older AND the newer half of the data
        sign = 1 if verdict == "take" else -1
        if o_avg is None or n_avg is None or o_avg * sign <= 0 or n_avg * sign <= 0:
            verdict, label = "unclear", label + ", but not in both halves of the time - could be one lucky spell"
    return dict(n=n, real=sum(not z["shadow"] for z in g), shadow=sum(z["shadow"] for z in g),
                win_rate=sum(r > 0 for r in rs) / n * 100, avg_r=avg, lo=lo, hi=hi, older_avg=o_avg, newer_avg=n_avg,
                verdict=verdict, label=label)


_PB = {}                           # (snapshot, coin, setup, side) -> which group it falls in for every condition (cached:
_PB_MAX = 400_000                  # the brains and the dashboard ask about the same past setups again and again)


def _bucket_names(rows):
    """For every row, its group name under each condition in PATTERN_FEATURES (same as calling each bucketer)."""
    global _PB
    if len(_PB) > _PB_MAX:
        _PB = {}
    cache, out = _PB, []
    for z in rows:
        f = z["f"]
        k = (id(f), z.get("coin"), z.get("setup"), z.get("side"))
        hit = cache.get(k) if f else None
        if hit is None or hit[0] is not f:
            names = tuple(bucket(z.get(key) if key in ("coin", "setup", "side") else f.get(key))
                          for key, _, _, bucket in PATTERN_FEATURES)
            hit = (f, names)
            if f:
                cache[k] = hit                            # keeps f alive, so its id can't be reused by another snapshot
        out.append(hit[1])
    return out


class _Cols:
    """The few numbers _group_stats reads, as plain lists (much quicker than reading them from each row's dict)."""
    def __init__(self, rows):
        self.r = np.array([z["r"] for z in rows], dtype=object)       # object arrays: picking rows gives back the
        self.t = np.array([z["t"] for z in rows], dtype=object)       # very same Python numbers (exact same sums)
        self.s = np.array([z["shadow"] for z in rows], dtype=object)


def _group_stats_idx(idx, c, split_t):
    """_group_stats for the rows at positions idx (in order) - the same arithmetic in the same order, so the same answer."""
    n = len(idx)
    idx = np.asarray(idx, dtype=np.intp)
    rs = c.r[idx].tolist()
    avg = sum(rs) / n
    sd = math.sqrt(sum([(r - avg) ** 2 for r in rs]) / (n - 1)) if n > 1 else 0.0
    half = PATTERN_Z * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (avg - half, avg + half) if half is not None else (None, None)
    ts = c.t[idx].tolist()
    old = [r for r, t in zip(rs, ts) if t < split_t]
    new = [r for r, t in zip(rs, ts) if t >= split_t]
    o_avg = sum(old) / len(old) if old else None
    n_avg = sum(new) / len(new) if new else None
    if n < PATTERN_MIN:
        verdict, label = "few", f"too few to tell ({n} of {PATTERN_MIN})"
    elif lo is not None and lo > 0:
        verdict, label = "take", "wins beyond luck"
    elif hi is not None and hi < 0:
        verdict, label = "avoid", "loses beyond luck"
    else:
        verdict, label = "unclear", "can't tell from break-even yet"
    if verdict in ("take", "avoid"):                      # must hold in the older AND the newer half of the data
        sign = 1 if verdict == "take" else -1
        if o_avg is None or n_avg is None or o_avg * sign <= 0 or n_avg * sign <= 0:
            verdict, label = "unclear", label + ", but not in both halves of the time - could be one lucky spell"
    sh = c.s[idx].tolist()
    shadow = sum(sh)
    return dict(n=n, real=sum([not v for v in sh]), shadow=shadow,
                win_rate=len([r for r in rs if r > 0]) / n * 100, avg_r=avg, lo=lo, hi=hi, older_avg=o_avg, newer_avg=n_avg,
                verdict=verdict, label=label)


def pattern_report(rows):
    """For each condition (RSI, delta, trend, session...), how its groups did. Verdicts are strict on purpose:
    at least PATTERN_MIN trades, a 99% range clear of break-even, and the same result in the older and newer half."""
    if not rows:
        return dict(n=0, real=0, shadow=0, features=[], take=[], avoid=[])
    split_t = rows[len(rows) // 2]["t"]
    cols = _Cols(rows)
    out = dict(overall=_group_stats_idx(range(len(rows)), cols, split_t), n=len(rows), real=sum(not z["shadow"] for z in rows),
               shadow=sum(z["shadow"] for z in rows), first=rows[0]["t"], last=rows[-1]["t"], features=[], take=[], avoid=[])
    by_feature = list(zip(*_bucket_names(rows)))
    for fi, (key, title, about, bucket) in enumerate(PATTERN_FEATURES):
        codes, uniq = pd.factorize(np.array(by_feature[fi], dtype=object), use_na_sentinel=True)   # None -> left out
        order_ = np.argsort(codes, kind="stable")
        sc = codes[order_]
        cuts = np.flatnonzero(np.diff(sc)) + 1
        groups = {}
        for part in np.split(order_, cuts):              # rows of one group, in their original order
            if len(part) and codes[part[0]] >= 0:
                groups[uniq[codes[part[0]]]] = part
        if not groups:
            continue
        order = getattr(bucket, "order", None) or sorted(groups)
        names = [n for n in order if n in groups] + sorted(n for n in groups if n not in order)
        gs = []
        for name in names:
            st = _group_stats_idx(groups[name], cols, split_t)
            st["name"] = name
            gs.append(st)
            if st["verdict"] in ("take", "avoid") and len(names) > 1:    # one group = just the overall result
                out[st["verdict"]].append(dict(feature=title, group=name, n=st["n"], avg_r=st["avg_r"], win_rate=st["win_rate"]))
        out["features"].append(dict(key=key, title=title, about=about, groups=gs, covered=sum(g["n"] for g in gs)))
    out["take"].sort(key=lambda g: -g["avg_r"])
    out["avoid"].sort(key=lambda g: g["avg_r"])
    return out


def brain_view(summary, closed, funnel, coin=None):
    """What a bot's brain has done (None for Project, which has no brain): skips, early exits, and how its
    target estimates compared with what really happened."""
    if summary is None:
        return None
    mine = [x for x in closed if not coin or coin_of(x) == coin]
    exits = [x for x in mine if str(x.get("exit_note", "")).startswith("the brain")]
    est = [x for x in mine if (x.get("brain") or {}).get("state") == "ready"]
    hit = [x for x in est if x.get("why") == "target"]
    f = funnel_view(funnel, coin) or {}
    return dict(summary, skipped=(f.get("skips") or {}).get("brain", 0), exits=len(exits),
                exit_r=sum(x["r"] for x in exits), estimated=len(est),
                avg_p_target=sum(x["brain"]["p_target"] for x in est) / len(est) if est else None,
                hit_rate=len(hit) / len(est) if est else None)


DECISION_WORDS = dict(exit="Closed early", hold="Kept the plan (close calls)", stop_to_be="Stop to breakeven",
                      stop_lock="Locked in profit with the stop", stop_tighten="Tightened the stop", target_closer="Target brought closer",
                      target_further="Target pushed further", other="Other")


def _strict(vals):
    """Average with a 99% range and a plain verdict (the same luck rules as everywhere else)."""
    n = len(vals)
    if not n:
        return dict(n=0, avg=None, lo=None, hi=None, verdict="few", label="none yet")
    avg = sum(vals) / n
    sd = math.sqrt(sum((v - avg) ** 2 for v in vals) / (n - 1)) if n > 1 else 0.0
    half = PATTERN_Z * sd / math.sqrt(n) if n > 1 else None
    lo, hi = (avg - half, avg + half) if half is not None else (None, None)
    if n < PATTERN_MIN:
        v, label = "few", f"too early to judge ({n} of {PATTERN_MIN})"
    elif lo > 0:
        v, label = "take", "helps, beyond luck"
    elif hi < 0:
        v, label = "avoid", "hurts, beyond luck"
    else:
        v, label = "unclear", "can't tell yet"
    return dict(n=n, avg=avg, lo=lo, hi=hi, verdict=v, label=label)


def _running_avg(trades, points=150):
    xs = sorted(trades, key=lambda x: x["exit_time"])
    out, tot = [], 0.0
    step = max(1, len(xs) // points)
    for n, x in enumerate(xs, 1):
        tot += float(x.get("r", 0.0))
        if n % step == 0 or n == len(xs):
            out.append([int(x["exit_time"]), round(tot / n, 4)])
    return out


def brain_tab(b, project, decisions, coin=None):
    """Everything the Brain tab shows for one bot's brain: growth, stage, what it learned (and since when), how honest
    its odds have been, what each kind of in-trade decision was worth, and its running average against Project."""
    br = b["brain"]
    mine = [x for x in b["closed"] if not coin or coin_of(x) == coin]
    n, need = br.get("memory", 0), br.get("need", 60)
    model = br.get("model")
    stage = ("watching" if n < need else
             "acting" if (model is None or model.get("state") == "checked") else "acting on similar setups (model not trusted yet)")
    learned = [dict(text=k, since=t) for k, t in sorted((br.get("beliefs") or {}).items(), key=lambda kv: -kv[1])]
    est = [x for x in mine if (x.get("brain") or {}).get("state") == "ready" and x.get("why") in ("target", "stop", "time", "managed exit")]
    cal = []
    for lo, hi in ((0, .2), (.2, .4), (.4, .6), (.6, .8), (.8, 1.01)):
        g = [x for x in est if lo <= x["brain"]["p_target"] < hi]
        if g:
            cal.append(dict(band=f"{lo * 100:.0f}-{min(hi, 1) * 100:.0f}%", n=len(g),
                            said=sum(x["brain"]["p_target"] for x in g) / len(g), hit=sum(x["why"] == "target" for x in g) / len(g)))
    brier = (sum((x["brain"]["p_target"] - (x["why"] == "target")) ** 2 for x in est) / len(est)) if est else None
    dec = [d for d in decisions if not coin or d.get("coin", "BTC") == coin]
    rows = []
    for (bot, rule, kind) in sorted({(d["bot"], d["rule"], d["kind"]) for d in dec}):
        vals = [d["value"] for d in dec if (d["bot"], d["rule"], d["kind"]) == (bot, rule, kind)]
        rows.append(dict(bot=bot, rule=rule, kind=kind, what=DECISION_WORDS.get(kind, kind), **_strict(vals)))
    pc = [x for x in (project or {}).get("closed", []) if not coin or coin_of(x) == coin]
    skipped = (funnel_view(b.get("funnel"), coin) or {}).get("skips", {}).get("brain", 0)
    return dict(stage=stage, memory=n, need=need, growth=br.get("growth") or [], learned=learned,
                diary=list(reversed(br.get("diary") or []))[:40], calibration=cal, brier=brier, estimated=len(est),
                model=model, decisions=rows, decisions_total=len(dec), skipped=skipped,
                curve=dict(bot=_running_avg(mine), project=_running_avg(pc)))


_PAT_MEMO = {}


def patterns_for(key, closed, shadows, coin=None):
    """pattern_report for one bot, re-worked only when its trades or shadow trades change (the page asks every 15s)."""
    sig = (key, coin, len(closed), closed[-1].get("exit_time") if closed else 0, len(shadows or []),
           (shadows or [{}])[-1].get("exit_time") if shadows else 0)
    hit = _PAT_MEMO.get((key, coin))
    if hit and hit[0] == sig:
        return hit[1]
    rep = pattern_report(pattern_rows(closed, shadows, coin))
    _PAT_MEMO[(key, coin)] = (sig, rep)
    return rep


def pnl_curve(trades):
    """Running P&L in $ (the simple chart): one point per closed trade, starting at 0."""
    tr = sorted(trades, key=lambda x: x["exit_time"])
    if not tr:
        return []
    out, cum = [[int(tr[0]["entry_time"]), 0.0]], 0.0
    for x in tr:
        cum += x["pnl"]
        out.append([int(x["exit_time"]), round(cum, 2)])
    return out


SKIP_LABEL = {"max_open": "Account full (max trades open)", "same": "Already in a trade on that coin", "cooldown": "Cooldown after a recent trade",
              "exposure": "Exposure cap (10x equity)", "rr": "Reward:risk too low after costs", "moved": "Price had already moved past the entry",
              "no_price": "No live price", "blocked": "Turned down by this bot's extra rule", "brain": "Its brain said skip",
              "unfilled": "Waited for a better entry that never came", "other": "Other"}


def skipped_view(shadows, coin=None, rows=300):
    """Setups the bot did NOT take, followed to the end as if taken: what skipping them was worth. Kept apart from real
    trades on purpose (they cost nothing and earned nothing)."""
    done = [x for x in shadows or [] if x.get("r") is not None and x.get("skip_kind") != "taken"
            and (not coin or coin_of(x) == coin)]
    done.sort(key=lambda x: x.get("exit_time") or x["time"])
    def stats(g):
        n = len(g)
        rs = [float(x["r"]) for x in g]
        tot = sum(rs)
        return dict(n=n, wins=sum(r > 0 for r in rs), win_rate=(sum(r > 0 for r in rs) / n * 100) if n else None,
                    avg_r=(tot / n) if n else None, total_r=tot)
    by = {}
    for x in done:
        by.setdefault(x.get("skip_kind") or "other", []).append(x)
    reasons = sorted(({"kind": k, "label": SKIP_LABEL.get(k, k), **stats(g)} for k, g in by.items()), key=lambda z: -z["n"])
    recent = [dict(time=int(x["time"]), coin=coin_of(x), setup=x["setup"], side=x["side"], skip=x.get("skip", ""),
                   kind=x.get("skip_kind"), entry=x.get("entry"), stop=x.get("stop"), target=x.get("target"),
                   result=x.get("result"), r=float(x["r"]), exit_time=x.get("exit_time"))
              for x in reversed(done[-rows:])]
    return dict(stats=stats(done), reasons=reasons, rows=recent, total=len(done))


def open_pnl(opened):
    """Live P&L of open trades (what you'd bank closing now, after the exit fee/slippage): $ and R, when known."""
    us = [x["unrealized"] for x in opened if x.get("unrealized") is not None]
    rs = [x["unrealized_r"] for x in opened if x.get("unrealized_r") is not None]
    return (round(sum(us), 2) if us else 0.0), (round(sum(rs), 3) if rs else 0.0), len(us) == len(opened)


def dashboard(bots, coin=None, now=None, max_rows=400, decisions=None):
    """Everything the dashboard shows. bots: list of dicts with key, name, strat, start, equity, closed, open, cfg, events,
    and optionally control (key of the bot it's compared against), funnel, rules_ver, versions, settings."""
    coin_ok = (lambda x: coin_of(x) == coin) if coin else (lambda x: True)
    out, by_key = [], {b["key"]: b for b in bots}
    for b in bots:
        closed = [x for x in b["closed"] if coin_ok(x)]
        opened = [x for x in b["open"] if coin_ok(x)]
        st = summarize(closed, b["start"])
        by = {}
        for x in closed:
            g = by.setdefault(x["setup"], dict(trades=0, wins=0, pnl=0.0, r=0.0))
            g["trades"] += 1
            g["wins"] += x["pnl"] > 0
            g["pnl"] += x["pnl"]
            g["r"] += x["r"]
        for g in by.values():
            g["win_rate"] = g["wins"] / g["trades"] * 100
            g["avg_r"] = g["r"] / g["trades"]
        by_coin = {}
        for x in b["closed"]:
            g = by_coin.setdefault(coin_of(x), dict(trades=0, wins=0, pnl=0.0, r=0.0))
            g["trades"] += 1
            g["wins"] += x["pnl"] > 0
            g["pnl"] += x["pnl"]
            g["r"] += x["r"]
        for g in by_coin.values():
            g["win_rate"] = g["wins"] / g["trades"] * 100
            g["avg_r"] = g["r"] / g["trades"]
        recent = sorted(closed, key=lambda x: -x["exit_time"])[:max_rows]
        u_usd, u_r, u_known = open_pnl(opened)
        curve = pnl_curve(closed)
        if opened and now and u_known:                    # the chart's last point: closed P&L + what's open right now
            curve = (curve or [[int(min(x["entry_time"] for x in opened)), 0.0]]) + [[int(now), round((curve[-1][1] if curve else 0.0) + u_usd, 2)]]
        trades = [dict({k: v for k, v in x.items() if k not in ("reasons", "mgmt", "features", "brain")}, id=trade_id(x), coin=coin_of(x),
                       exit_kind=exit_kind(x), reasons=x.get("reasons", {}), moves=len(x.get("mgmt") or [])) for x in recent]
        cfg = b["cfg"]
        row = dict(key=b["key"], name=b["name"], strat=b.get("strat", ""), control=b.get("control"), start=b["start"],
                   equity=b["equity"], stats=st, by_setup=by, by_coin=by_coin, pnl_curve=curve, curve_live=bool(opened and now and u_known),
                   open_pnl=u_usd, open_r=u_r, open_known=u_known,
                   equity_live=(b["equity"] + u_usd) if not coin else None,
                   skipped=skipped_view(b.get("shadows"), coin),
                   patterns_taken=patterns_for(b["key"] + ":taken", b["closed"], [], coin),
                   patterns_skipped=patterns_for(b["key"] + ":skipped", [], b.get("shadows"), coin),
                   trades=trades, trades_total=len(closed),
                   open=[dict({k: v for k, v in x.items() if k not in ("mgmt", "features", "brain")}, id=trade_id(x), coin=coin_of(x),
                              moves=len(x.get("mgmt") or [])) for x in opened],
                   exits=exit_table(closed), funnel=funnel_view(b.get("funnel"), coin),
                   rules_ver=b.get("rules_ver"), versions=version_table(closed, b.get("versions"), b.get("rules_ver")),
                   settings=b.get("settings") or [], risk_pct=cfg.get("risk_pct"), max_hold_h=cfg.get("max_hold_h"),
                   max_open=cfg.get("max_open"), enabled=b.get("enabled", True),
                   events=[e for e in (b.get("events") or [])[-150:] if not coin or e.get("coin", "BTC") == coin],
                   brain=brain_view(b.get("brain"), b["closed"], b.get("funnel"), coin),
                   shadows_open=sum(1 for x in (b.get("shadows_open") or []) if not coin or coin_of(x) == coin))
        if b.get("brain") is not None:
            row["brain_tab"] = brain_tab(b, by_key.get("b3"), decisions or [], coin)
        ctl = by_key.get(b.get("control"))
        if ctl:
            row["vs"] = side_by_side([x for x in ctl["closed"] + ctl["open"] if coin_ok(x)], closed + opened,
                                     cfg.get("max_open", 4))
        out.append(row)
    return dict(bots=out, coin=coin, now=now)


JOURNAL_PAGE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bot dashboard · crypto terminal</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root { --up:#26d0a5; --down:#ff5b6b; --dim:#7a8699; --faint:#4b5566; --text:#e2e8f0; --line:rgba(148,163,184,.1); --acc:#22d3ee;
        --mono:'JetBrains Mono',ui-monospace,Consolas,monospace; --sans:Inter,system-ui,sans-serif; }
* { box-sizing:border-box; }
body { margin:0; background:radial-gradient(1000px 600px at 50% -10%,#0c1424,#05070d 60%) fixed; color:var(--text); font:13px/1.5 var(--sans); padding:26px 28px 60px; }
h1 { margin:0 0 4px; font-size:22px; } h1 b { background:linear-gradient(90deg,#22d3ee,#a78bfa); -webkit-background-clip:text; background-clip:text; color:transparent; }
.lead { color:var(--dim); margin-bottom:16px; max-width:920px; }
.tabs { display:flex; gap:6px; margin-bottom:16px; flex-wrap:wrap; }
.tabs button { background:rgba(255,255,255,.03); color:var(--dim); border:1px solid var(--line); border-radius:8px; padding:5px 12px; font:500 12px var(--sans); cursor:pointer; }
.tabs button.on { color:#03141a; background:linear-gradient(135deg,#22d3ee,#67e8f9); border-color:transparent; font-weight:600; }
section { background:rgba(12,16,26,.72); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin-bottom:16px; }
h2 { margin:0; font-size:15px; letter-spacing:.5px; } h2 span { color:var(--dim); font-weight:400; font-size:12px; margin-left:8px; }
.sub { color:var(--dim); font-size:12px; margin:2px 0 12px; }
.kpis { display:grid; grid-template-columns:repeat(7,1fr); gap:10px; margin-bottom:12px; }
.kpis div { background:rgba(255,255,255,.03); border:1px solid rgba(148,163,184,.08); border-radius:10px; padding:10px 12px; }
.kpis b { display:block; font:600 19px var(--mono); } .kpis i { font-style:normal; color:var(--dim); font-size:11px; }
.up { color:var(--up); } .down { color:var(--down); } .dim { color:var(--dim); }
table { width:100%; border-collapse:collapse; font-size:12px; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid rgba(148,163,184,.08); white-space:nowrap; }
th { color:var(--dim); font-weight:500; } table.small { max-width:560px; margin-bottom:8px; }
.two { display:grid; grid-template-columns:minmax(0,560px) 1fr; gap:18px; align-items:start; }
.eq { height:200px; }
#trades tr.t { cursor:pointer; } #trades tr.t:hover td { background:rgba(34,211,238,.06); }
#trades td.why { max-width:340px; overflow:hidden; text-overflow:ellipsis; color:var(--dim); }
.pill { font:600 10px var(--sans); letter-spacing:.6px; padding:2px 7px; border-radius:6px; }
.pill.win { background:rgba(38,208,165,.14); color:var(--up); } .pill.loss { background:rgba(255,91,107,.14); color:var(--down); }
.pill.open { background:rgba(34,211,238,.14); color:var(--acc); } .pill.flat { background:rgba(148,163,184,.14); color:#cbd5e1; }
.empty { color:var(--dim); padding:30px 0; text-align:center; }
/* detail drawer */
#shade { position:fixed; inset:0; background:rgba(2,4,8,.6); backdrop-filter:blur(2px); display:none; z-index:10; }
#drawer { position:fixed; top:0; right:0; bottom:0; width:min(860px, 100%); background:#0a0f19; border-left:1px solid var(--line);
          z-index:11; transform:translateX(100%); transition:transform .18s ease; overflow-y:auto; padding:20px 24px 40px; }
body.open #shade { display:block; } body.open #drawer { transform:none; }
#drawer .x { position:absolute; top:14px; right:16px; background:none; border:1px solid var(--line); color:var(--dim); border-radius:8px; width:30px; height:30px; font-size:18px; cursor:pointer; }
#drawer .x:hover { color:var(--text); border-color:rgba(34,211,238,.5); }
.dh { display:flex; align-items:center; gap:10px; flex-wrap:wrap; padding-right:40px; } .dh h3 { margin:0; font-size:17px; }
.verdict { margin:10px 0 14px; padding:10px 12px; border-radius:10px; background:rgba(255,255,255,.03); border:1px solid var(--line); font-size:13.5px; }
#tchart { height:330px; border:1px solid var(--line); border-radius:10px; overflow:hidden; margin-bottom:6px; }
.legend { font-size:11px; color:var(--dim); margin-bottom:14px; display:flex; gap:14px; flex-wrap:wrap; }
.legend i { display:inline-block; width:14px; height:0; border-top:2px solid; vertical-align:middle; margin-right:5px; }
.grid2 { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
.box { background:rgba(255,255,255,.025); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
.box h4 { margin:0 0 8px; font:600 10.5px var(--sans); letter-spacing:1.2px; text-transform:uppercase; color:var(--dim); }
.box ul { margin:0; padding-left:18px; } .box li { margin:4px 0; }
.box.good { border-color:rgba(38,208,165,.25); } .box.good h4 { color:var(--up); }
.box.bad { border-color:rgba(255,91,107,.25); } .box.bad h4 { color:var(--down); }
.kv { display:grid; grid-template-columns:auto 1fr; gap:4px 14px; font-size:12.5px; } .kv span:nth-child(odd) { color:var(--dim); }
.kv span:nth-child(even) { font-family:var(--mono); }
.nums { display:grid; grid-template-columns:repeat(4,1fr); gap:8px; margin:14px 0; }
.nums div { background:rgba(255,255,255,.025); border:1px solid var(--line); border-radius:8px; padding:7px 10px; }
.nums b { display:block; font:600 14px var(--mono); } .nums i { font-style:normal; font-size:10.5px; color:var(--dim); }
.tl { list-style:none; margin:0; padding:0; } .tl li { display:flex; gap:12px; padding:4px 0; border-left:2px solid rgba(34,211,238,.25); padding-left:12px; position:relative; }
.tl li::before { content:''; position:absolute; left:-5px; top:11px; width:8px; height:8px; border-radius:50%; background:var(--acc); }
.tl .when { font-family:var(--mono); color:var(--dim); min-width:116px; }
@media (max-width: 900px) { .kpis { grid-template-columns:repeat(3,1fr); } .two, .grid2 { grid-template-columns:1fr; } .nums { grid-template-columns:repeat(2,1fr); }
  body { padding:16px 12px 40px; } #drawer { padding:16px 14px 40px; } }
/* dashboard makeover */
.views { display:flex; gap:4px; margin-bottom:12px; flex-wrap:wrap; border-bottom:1px solid var(--line); padding-bottom:10px; }
.views button { background:none; color:var(--dim); border:1px solid transparent; border-radius:8px; padding:7px 13px; font:600 12.5px var(--sans); cursor:pointer; }
.views button:hover { color:var(--text); }
.views button.on { color:var(--text); background:rgba(34,211,238,.1); border-color:rgba(34,211,238,.35); }
.views .grp { display:flex; align-items:center; gap:2px; padding-right:10px; margin-right:6px; border-right:1px solid var(--line); }
.views .grp:last-child { border-right:none; }
.views .grp > span { font:600 9.5px var(--sans); letter-spacing:1px; text-transform:uppercase; color:var(--faint); margin-right:4px; }
#updated { color:var(--faint); font-size:11.5px; } #updated.stale { color:#fbbf24; }
.ghost { font-style:italic; opacity:.85; }
.filters { display:flex; gap:14px; flex-wrap:wrap; align-items:center; margin-bottom:14px; }
.filters .tabs { margin:0; } .filters label { color:var(--faint); font-size:11px; text-transform:uppercase; letter-spacing:1px; margin-right:4px; }
.wrap { overflow-x:auto; }
.chips { display:flex; gap:6px; flex-wrap:wrap; margin:8px 0 10px; }
.chip { display:inline-flex; align-items:center; gap:6px; font:500 11.5px var(--sans); padding:4px 10px; border-radius:20px; cursor:pointer;
        border:1px solid var(--line); color:var(--dim); background:rgba(255,255,255,.02); user-select:none; }
.chip i { width:9px; height:9px; border-radius:50%; display:inline-block; } .chip.off { opacity:.4; text-decoration:line-through; }
.pnl { height:340px; }
.verd { font-size:11.5px; padding:2px 8px; border-radius:6px; white-space:normal; display:inline-block; }
.verd.early, .verd.none { background:rgba(252,211,77,.1); color:#fcd34d; } .verd.good { background:rgba(38,208,165,.12); color:var(--up); }
.verd.bad { background:rgba(255,91,107,.12); color:var(--down); } .verd.unclear { background:rgba(148,163,184,.12); color:#cbd5e1; }
.cards { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr)); gap:14px; }
.cards > *, .two > *, .big3 > * { min-width:0; } section { min-width:0; overflow:hidden; }
.card { background:rgba(255,255,255,.025); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
.card h3 { margin:0 0 4px; font-size:14px; } .card .sub { margin-bottom:10px; }
.big3 { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin:10px 0 14px; }
.big3 > div { background:rgba(255,255,255,.03); border:1px solid rgba(148,163,184,.08); border-radius:10px; padding:12px; }
.big3 h4 { margin:0 0 6px; font:600 10.5px var(--sans); letter-spacing:1.1px; text-transform:uppercase; color:var(--dim); }
.big3 b { display:block; font:600 18px var(--mono); margin-bottom:4px; } .big3 p { margin:0; color:var(--dim); font-size:12px; }
.plain { background:rgba(34,211,238,.05); border:1px solid rgba(34,211,238,.18); border-radius:10px; padding:10px 12px; margin:6px 0 12px; font-size:13px; }
.bar { display:flex; height:12px; border-radius:6px; overflow:hidden; background:rgba(255,255,255,.04); margin:6px 0 10px; }
.bar span { display:block; height:100%; }
.hbar { height:6px; border-radius:3px; background:rgba(34,211,238,.5); display:block; margin-top:3px; }
.key { display:flex; gap:12px; flex-wrap:wrap; font-size:11px; color:var(--dim); margin-bottom:12px; } .key i { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:4px; vertical-align:-1px; }
.code { font:600 12px var(--mono); background:rgba(255,255,255,.05); border-radius:5px; padding:1px 6px; }
tr.own td:first-child { color:var(--acc); }
@media (max-width: 900px) { .big3 { grid-template-columns:1fr; } .cards { grid-template-columns:1fr; } .pnl { height:260px; } .views button { padding:6px 9px; } }
</style></head><body>
<h1>Paper bots · <b>dashboard</b></h1>
<div class="lead">How every paper bot is doing, how Project's copies compare with Project, and every trade with the full story (click any trade).
All results are after fees and slippage. <span id="updated">loading...</span></div>
<div class="views" id="views"></div>
<div class="filters"><div class="tabs" id="ctabs"></div><div class="tabs" id="bsel"></div></div>
<div id="sections"><section class="empty">loading...</section></div>
<div id="shade"></div>
<div id="drawer"><button class="x" id="dx" title="close">×</button><div id="dbody"></div></div>
<script>
const $ = id => document.getElementById(id);
const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const tfmt = ms => { const d = new Date(ms); let h = d.getHours(), m = String(d.getMinutes()).padStart(2, '0');
  const ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12; return `${MON[d.getMonth()]} ${d.getDate()} ${h}:${m} ${ap}`; };
const dfmt = ms => { const d = new Date(ms); return `${MON[d.getMonth()]} ${d.getDate()}`; };
const usd = (v, d = 0) => v == null ? '--' : '$' + Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
const pz = v => v == null ? '--' : usd(v, Math.abs(v) >= 5000 ? 0 : Math.abs(v) >= 1 ? 2 : 4);   // a price, in sensible precision
const sUsd = v => v == null ? '--' : (v >= 0 ? '+' : '-') + usd(Math.abs(v), 2);
const sR = v => v == null ? '--' : (v >= 0 ? '+' : '') + v.toFixed(2) + 'R';
const cls = v => v == null ? '' : v >= 0 ? 'up' : 'down';
const pct = v => v == null ? '--' : v.toFixed(0) + '%';
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const SETUP = { SWEEP: 'Sweep & reversal', FVG: 'Wall-backed FVG', VWAP: 'VWAP reversion', REVERSAL: 'Reaction reversal', CONTINUATION: 'Trend continuation' };
const EXIT_COL = { target: '#26d0a5', stop: '#ff5b6b', 'moved stop': '#fbbf24', 'managed exit': '#a78bfa', time: '#64748b', other: '#94a3b8' };
const EXIT_SHORT = { target: 'target', stop: 'stop', 'moved stop': 'moved stop', 'managed exit': 'closed early', time: 'time limit', other: 'other', open: 'open' };
const BOT_COL = ['#22d3ee', '#f472b6', '#a78bfa', '#fbbf24', '#34d399', '#fb923c', '#60a5fa', '#e879f9'];
// tabs in three groups: what the bots actually traded, the setups they passed on (never mixed in with real results),
// and what they learned from both
const VIEW_GROUPS = [['Trades taken', [['overview', 'Overview'], ['trades', 'Trades'], ['bot', 'Bot detail'], ['exits', 'How trades ended'], ['vs', 'Side by side']]],
                     ['Not taken', [['skipped', 'Skipped setups'], ['signals', 'Signals']]],
                     ['Learning', [['patterns', 'Patterns'], ['brain', 'Brain'], ['rules', 'Rules']]]];
const VIEWS = VIEW_GROUPS.flatMap(g => g[1]);
const COINS = ['BTC', 'ETH', 'SOL', 'ZEC'];
async function getJSON(u) { const r = await fetch(u, { cache: 'no-store' }); if (!r.ok) throw new Error(r.status); return r.json(); }
const store = (k, v) => { localStorage.setItem(k, typeof v === 'string' ? v : JSON.stringify(v)); };
let data = null, detailChart = null, openId = null, charts = [], lastOk = 0;
let view = localStorage.getItem('dashView') || 'overview';
let ctab = localStorage.getItem('journalCoin') || 'all';
let botSel = localStorage.getItem('journalTab') || 'b3';            // the bot shown on "Bot detail"
let tradeBot = localStorage.getItem('dashTradeBot') || 'all';
let vsSel = localStorage.getItem('dashVs') || '';
let brainSel = localStorage.getItem('dashBrain') || 'b8';
let hidden = new Set(JSON.parse(localStorage.getItem('dashHidden') || '[]'));   // bots switched off on the P&L chart
if (!VIEWS.some(v => v[0] === view)) view = 'overview';
const colorOf = k => BOT_COL[Math.max(0, data.bots.findIndex(b => b.key === k)) % BOT_COL.length];
const botName = k => (data.bots.find(b => b.key === k) || {}).name || k;
const pf = st => st.profit_factor === null || st.profit_factor === undefined ? '--' : (st.profit_factor > 1e9 ? '∞' : st.profit_factor.toFixed(2));
const verd = c => `<span class="verd ${c.level}">${esc(c.label)}</span>`;
const range = c => c.lo == null ? '--' : `${sR(c.lo)} to ${sR(c.hi)}`;
const coinWord = () => ctab === 'all' ? 'all coins' : ctab;
const section = (title, note, body) => `<section><h2>${title}${note ? ` <span>${note}</span>` : ''}</h2>${body}</section>`;
const table = (head, rows, empty) => `<div class="wrap"><table><tr>${head.map(h => `<th>${h}</th>`).join('')}</tr>${rows.length ? rows.join('') : `<tr><td colspan="${head.length}" class="empty">${empty}</td></tr>`}</table></div>`;

// ---------------- Overview: one table for every bot + the simple P&L chart ----------------
function compare(bots) {
  const rows = bots.map(b => { const st = b.stats, c = st.confidence; return `<tr class="cmp" data-k="${b.key}" style="cursor:pointer">
    <td><span class="chip" style="border:none;padding:0;cursor:pointer"><i style="background:${colorOf(b.key)}"></i></span> <b>${esc(b.name)}</b>${b.enabled ? '' : ' <span class="dim">(paused)</span>'}<br><span class="dim" style="white-space:normal">${esc(b.strat)}</span></td>
    <td class="${cls(st.pnl)}">${sUsd(st.pnl)}<br><span class="dim">${st.return_pct >= 0 ? '+' : ''}${st.return_pct.toFixed(1)}%</span></td>
    <td class="${b.open.length ? cls(b.open_pnl) : 'dim'}">${b.open.length ? sUsd(b.open_pnl) + `<br><span class="dim">${sR(b.open_r)}</span>` : '--'}</td>
    <td>${st.trades}</td><td>${b.open.length}</td>
    <td>${st.trades ? pct(st.win_rate) : '--'}</td><td class="${cls(st.avg_r)}">${st.trades ? sR(st.avg_r) : '--'}</td><td class="dim">${range(c)}</td>
    <td>${pf(st)}</td><td class="down">${st.max_drawdown_pct.toFixed(1)}%</td><td style="min-width:170px">${verd(c)}</td></tr>`; });
  return section('Compare bots', `each bot has its own $10,000 paper account · ${coinWord()} · click a row for that bot's details`,
    table(['bot', 'closed P&L', 'open P&L (live)', 'closed', 'open', 'win rate', 'avg per trade', 'likely range', 'profit factor', 'max drawdown', 'verdict'], rows, 'no bots')
    + `<div class="sub" style="margin-top:8px">"Closed P&L" is banked. "Open P&L" is what the open trades would bank if closed right now (after the exit fee),
       so it moves with the price. Every other column counts closed trades only.<br>"Avg per trade" is in R (1R = the amount risked), after fees and slippage. "Likely range" is where the true average
       probably sits (95%) given how many trades there are: while it straddles 0, the bot can't be told apart from break-even yet.</div>`);
}
function skippedOverview(bots) {
  const rows = bots.map(b => { const s = b.skipped.stats; return `<tr class="cmp" data-sk="${b.key}" style="cursor:pointer"><td><b>${esc(b.name)}</b></td>
    <td>${s.n}</td><td>${s.n ? pct(s.win_rate) : '--'}</td><td class="${cls(s.avg_r)}">${s.n ? sR(s.avg_r) : '--'}</td>
    <td class="${cls(s.total_r)}">${s.n ? sR(s.total_r) : '--'}</td>
    <td class="dim" style="white-space:normal">${!s.n ? 'none finished yet' : s.total_r < 0 ? `Skipping them <span class="up">saved ${sR(-s.total_r)}</span>` : `Skipping them <span class="down">missed ${sR(s.total_r)}</span>`}</td></tr>`; });
  return section('Setups the bots did not take', `kept apart from real trades: no money in or out · followed to the end as if taken · ${coinWord()} · click a row for the list`,
    table(['bot', 'skipped & finished', 'would have won', 'avg would-have', 'total would-have', 'so far'], rows, 'no bots'));
}
function pnlChart(bots) {
  const chips = bots.map(b => `<span class="chip ${hidden.has(b.key) ? 'off' : ''}" data-k="${b.key}"><i style="background:${colorOf(b.key)}"></i>${esc(b.name)}</span>`).join('');
  return section('Profit & loss', `running total in $ from closed trades; the last point adds open trades at today's price · ${coinWord()} · tap a name to hide or show it`,
    `<div class="chips" id="pnlchips">${chips}</div><div class="pnl" id="pnlchart"></div>`);
}
function drawPnl(bots) {
  const el = $('pnlchart'); if (!el) return;
  const shown = bots.filter(b => !hidden.has(b.key) && b.pnl_curve.length > 1);
  if (!shown.length) { el.innerHTML = '<div class="empty">The chart fills in after the first closed trade.</div>'; return; }
  const ch = LightweightCharts.createChart(el, { autoSize: true, layout: { background: { color: 'transparent' }, textColor: '#8b97ab', fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.06)' } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)' }, timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true } });
  charts.push(ch);
  const off = -new Date().getTimezoneOffset() * 60;
  shown.forEach(b => {
    const s = ch.addLineSeries({ color: colorOf(b.key), lineWidth: 2, title: innerWidth > 700 ? b.name : '', priceFormat: { type: 'price', precision: 0, minMove: 1 } });
    const pts = [], seen = new Set();
    b.pnl_curve.forEach(([t, v]) => { let s_ = Math.floor(t / 1000); while (seen.has(s_)) s_++; seen.add(s_); pts.push({ time: s_ + off, value: v }); });
    s.setData(pts.sort((a, c) => a.time - c.time));
  });
  ch.timeScale().fitContent();
}

// ---------------- Side by side: each Project copy against Project, trade by trade ----------------
function vsVerdict(s) {
  const d = s.both.diff;
  if (!s.both.closed) return 'No shared trades have closed yet.';
  if (d.n < 30) return `Too early to judge: ${d.n} shared trade${d.n > 1 ? 's' : ''} closed so far (about 30 needed).`;
  if (d.lo > 0) return 'Its extra rule is helping on the shared trades, by more than normal luck would explain.';
  if (d.hi < 0) return 'Its extra rule is hurting on the shared trades, by more than normal luck would explain.';
  return 'No clear difference on the shared trades yet.';
}
function vsSummary(clones) {
  const rows = clones.map(b => { const s = b.vs.summary; return `<tr class="cmp" data-vs="${b.key}" style="cursor:pointer"><td><b>${esc(b.name)}</b></td>
    <td>${s.both.n}</td><td class="${cls(s.both.diff.avg)}">${s.both.closed ? sR(s.both.diff.avg) : '--'}</td>
    <td>${s.control_only.n}${s.control_only.closed ? ` <span class="dim">(Project made ${sR(s.control_only.avg)} on them)</span>` : ''}</td>
    <td>${s.other_only.n}${s.other_only.closed ? ` <span class="${cls(s.other_only.avg)}">${sR(s.other_only.avg)}</span>` : ''}</td>
    <td style="white-space:normal;min-width:200px" class="dim">${esc(vsVerdict(s))}</td></tr>`; });
  return section('The experiment at a glance', `each copy against Project (the control) · ${coinWord()} · click a row to see its trades`,
    table(['copy', 'shared trades', 'difference per shared trade', 'Project trades it skipped', 'extra trades it took', 'so far'], rows, 'no copies'));
}
function vsDetail(b) {
  const s = b.vs.summary, B = s.both, C = s.control_only, O = s.other_only;
  const trow = (r, why) => `<tr class="t" data-b="${why === 'p' ? 'b3' : b.key}" data-id="${r.id}"><td><b>${r.coin}</b></td><td>${SETUP[r.setup] || r.setup}</td>
    <td class="${r.side === 'long' ? 'up' : 'down'}">${r.side}</td><td>${tfmt(r.entry_time)}</td><td>${EXIT_SHORT[r.exit]}${r.moves ? ` · ${r.moves} move${r.moves > 1 ? 's' : ''}` : ''}</td>
    <td class="${cls(r.r)}">${sR(r.r)}</td><td class="dim" style="white-space:normal">${esc(r.why || '')}</td></tr>`;
  const both = b.vs.both.map(p => { const d = p.o.r != null && p.c.r != null ? p.o.r - p.c.r : null; return `<tr class="t" data-b="${b.key}" data-id="${p.o.id}"><td><b>${p.c.coin}</b></td>
    <td>${SETUP[p.c.setup] || p.c.setup}</td><td class="${p.c.side === 'long' ? 'up' : 'down'}">${p.c.side}</td><td>${tfmt(p.c.entry_time)}</td>
    <td class="${cls(p.c.r)}">${sR(p.c.r)} <span class="dim">${EXIT_SHORT[p.c.exit]}</span></td>
    <td class="${cls(p.o.r)}">${sR(p.o.r)} <span class="dim">${EXIT_SHORT[p.o.exit]}${p.o.moves ? ` · ${p.o.moves} move${p.o.moves > 1 ? 's' : ''}` : ''}</span></td>
    <td class="${cls(d)}"><b>${d == null ? '--' : sR(d)}</b></td></tr>`; });
  const head = ['coin', 'setup', 'side', 'entered', 'ended', 'R', 'why only one bot took it'];
  return section(esc(b.name) + ' vs Project', esc(b.strat), `<div class="plain">${esc(vsVerdict(s))}</div>
    <div class="big3">
      <div><h4>Both took the trade</h4><b>${B.n}</b><p>${B.closed ? `On the ${B.closed} closed: Project ${sR(B.control_avg)}, this copy ${sR(B.other_avg)} per trade.
         Better on ${B.better}, worse on ${B.worse}, same on ${B.same} (${sUsd(B.diff_pnl)} in total).` : 'none closed yet'}</p></div>
      <div><h4>Only Project took it</h4><b>${C.n}</b><p>${C.closed ? `Project made ${sR(C.total_r)} in total on them (${C.winners} won, ${C.losers} lost).
         ${C.total_r < 0 ? 'Skipping them helped this copy.' : 'Skipping them cost this copy.'}` : 'none closed yet'}</p></div>
      <div><h4>Only this copy took it</h4><b>${O.n}</b><p>${O.closed ? `It made ${sR(O.total_r)} in total on them (${O.winners} won, ${O.losers} lost).` : 'none closed yet'}</p></div>
    </div>
    <h4 class="dim" style="margin:6px 0">Same trade, both bots <span style="font-weight:400">· newest first · click for the copy's full story</span></h4>
    ${table(['coin', 'setup', 'side', 'entered', 'Project', 'this copy', 'difference'], both, 'no shared trades yet')}
    <h4 class="dim" style="margin:16px 0 6px">Only Project took it</h4>${table(head, b.vs.control_only.map(r => trow(r, 'p')), 'none')}
    <h4 class="dim" style="margin:16px 0 6px">Only this copy took it</h4>${table(head, b.vs.other_only.map(r => trow(r, 'o')), 'none')}`);
}

// ---------------- How trades ended ----------------
function exitsView(bots) {
  const kinds = Object.keys(EXIT_COL);
  const key = `<div class="key">${kinds.map(k => `<span><i style="background:${EXIT_COL[k]}"></i>${EXIT_SHORT[k]}</span>`).join('')}</div>`;
  const cards = bots.map(b => { const n = b.stats.trades;
    const bar = n ? `<div class="bar">${b.exits.map(e => `<span title="${esc(e.label)}: ${e.trades}" style="width:${e.share}%;background:${EXIT_COL[e.kind]}"></span>`).join('')}</div>` : '';
    const rows = b.exits.map(e => `<tr><td><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${EXIT_COL[e.kind]};margin-right:6px"></i>${esc(e.label)}</td>
      <td>${e.trades} <span class="dim">(${pct(e.share)})</span></td><td>${pct(e.win_rate)}</td><td class="${cls(e.avg_r)}">${sR(e.avg_r)}</td><td class="${cls(e.pnl)}">${sUsd(e.pnl)}</td></tr>`);
    return `<div class="card"><h3>${esc(b.name)}</h3><div class="sub">${n} closed trade${n === 1 ? '' : 's'} · ${coinWord()}</div>${bar}
      ${table(['how it ended', 'trades', 'win rate', 'avg', 'P&L'], rows, 'no closed trades yet')}</div>`; }).join('');
  return section('How trades ended', 'target, stop, a moved stop (breakeven or trailed), closed early, or the time limit', key + `<div class="cards">${cards}</div>`
    + `<div class="sub" style="margin-top:10px">A "moved stop" is a stop the bot had tightened before it was hit (Breakeven, Smart Exits). Compare the share of
       full stop-outs and the average win between Project and its copies to see what each extra rule changes.</div>`);
}

// ---------------- Signals: what happened to every setup each bot found ----------------
function signalsView(bots) {
  const since = Math.min(...bots.map(b => b.funnel ? b.funnel.since : Date.now()));
  const cards = bots.map(b => { const f = b.funnel;
    if (!f || !f.found && !f.missed) return `<div class="card"><h3>${esc(b.name)}</h3><div class="empty">no setups found yet</div></div>`;
    const not = f.found - f.taken, mx = Math.max(1, ...f.skip_rows.map(r => r.n));
    const rows = f.skip_rows.map(r => `<tr><td style="white-space:normal">${esc(r.label)}<span class="hbar" style="width:${r.n / mx * 100}%"></span></td><td>${r.n}</td></tr>`);
    return `<div class="card"><h3>${esc(b.name)}</h3><div class="big3" style="grid-template-columns:repeat(3,1fr)">
      <div><h4>Setups found</h4><b>${f.found}</b></div><div><h4>Taken</h4><b class="up">${f.taken}</b><p>${f.found ? pct(f.taken / f.found * 100) : '--'}</p></div>
      <div><h4>Not taken</h4><b class="${not ? 'down' : ''}">${not}</b></div></div>
      ${not ? table(['why it wasn\'t taken', 'times'], rows, '') : ''}
      ${f.missed ? `<div class="sub" style="margin-top:8px">${f.missed} candle${f.missed > 1 ? 's' : ''} skipped because the futures delta never arrived.</div>` : ''}</div>`; }).join('');
  return section('Signals', `every setup each bot found, and why some weren't traded · ${coinWord()} · counting since ${dfmt(since)}`,
    `<div class="plain">If a bot often can't trade because its account is full (4 trades open), its results say more about timing than about its rules.
     Setups a Project copy's extra rule turned down don't show here: they're on the Side by side tab as "Only Project took it".</div><div class="cards">${cards}</div>`);
}

// ---------------- Patterns: which conditions win, from real trades + what skipped setups WOULD have done ----------------
const PV = { take: 'good', avoid: 'bad', unclear: 'unclear', few: 'early' };
function patternsView(b) {
  const common = `Each group gets a verdict only with 30+ results, a strict 99% range clear of break-even, and the same result in the older and the
    newer half of the data, so a lucky spell doesn't count.`;
  return patternBlock(b, b.patterns_taken, 'Patterns in trades it took',
      `<div class="plain">Only <b>real trades</b> ${esc(b.name)} took, with their real results (stop moves and early exits included). ${common}</div>`, 'trades')
    + patternBlock(b, b.patterns_skipped, 'Patterns in setups it skipped',
      `<div class="plain">Only <b>setups it did not take</b> (account full, cooldown, an extra rule, its brain...), followed to the end on 1-minute candles as if taken.
       Not real money: this shows which skipped situations would have paid. ${common} The bots' brains learn from both kinds together.</div>`, 'skipped setups');
}
function patternBlock(b, p, title, intro, word) {
  p = p || { n: 0, features: [], take: [], avoid: [] };
  if (!p.n) return section(title, `${esc(b.name)} · ${coinWord()}`, intro + `<div class="empty">Nothing yet${word === 'skipped setups' && b.shadows_open
    ? ` (${b.shadows_open} skipped setup${b.shadows_open > 1 ? 's' : ''} being followed now)` : ''}.</div>`);
  const o = p.overall;
  const li = (arr, empty) => arr.length ? `<ul style="margin:0;padding-left:18px">${arr.slice(0, 6).map(g => `<li>${esc(g.feature)}: <span style="font-weight:600;color:var(--text)">${esc(g.group)}</span>
    <span class="${cls(g.avg_r)}">${sR(g.avg_r)}</span> <span class="dim">(${g.n})</span></li>`).join('')}</ul>` : `<p>${empty}</p>`;
  const head = `<div class="big3">
      <div><h4>All ${word}</h4><b class="${cls(o.avg_r)}">${sR(o.avg_r)}</b><p>${p.n} finished · ${pct(o.win_rate)} won</p></div>
      <div><h4>Proven winners</h4>${li(p.take, 'none proven yet')}</div>
      <div><h4>Proven losers</h4>${li(p.avoid, 'none proven yet')}</div></div>`;
  const cards = p.features.map(f => {
    const rows = f.groups.map(g => `<tr><td style="white-space:normal">${esc(g.name)}</td><td>${g.n}</td>
      <td>${pct(g.win_rate)}</td><td class="${cls(g.avg_r)}">${sR(g.avg_r)}</td><td class="dim">${g.lo == null ? '--' : sR(g.lo) + ' to ' + sR(g.hi)}</td>
      <td><span class="verd ${PV[g.verdict]}">${esc(g.label)}</span></td></tr>`);
    return `<div class="card"><h3>${esc(f.title)}</h3><div class="sub">${esc(f.about)}${f.covered < p.n ? ` · ${f.covered} of ${p.n} have this number` : ''}</div>
      ${table(['group', word === 'trades' ? 'trades' : 'setups', 'won', 'avg', 'likely range', 'verdict'], rows, '')}</div>`; }).join('');
  return section(title, `${esc(b.name)} · ${coinWord()} · ${dfmt(p.first)} to ${dfmt(p.last)}`, intro + head
    + `<details><summary class="dim" style="cursor:pointer;margin:4px 0 10px">every condition, group by group (${p.features.length})</summary>
       <div class="cards" style="grid-template-columns:repeat(auto-fill,minmax(min(600px,100%),1fr))">${cards}</div></details>`);
}

// ---------------- Brain: one bot's brain growing - what it learned, how honest its odds are, what its decisions were worth ----------------
const STAGE_TXT = { watching: 'Watching: it takes every setup its rules allow while memory fills up.', acting: 'Acting: it uses memory to skip setups, place entries and manage trades.' };
function brainView(b, bots) {
  if (!b) return section('Brain', '', '<div class="empty">No bot with a brain is running. (Project never gets one: it is the control group.)</div>');
  const t = b.brain_tab, nameOf = k => (bots.find(x => x.key === k) || {}).name || k;
  const pctMem = Math.min(100, t.memory / t.need * 100);
  const stage = `<div class="plain"><b>Stage: ${esc(t.stage)}.</b> ${esc(STAGE_TXT[t.stage] || 'It uses memory, but its model hasn\'t passed the check on newer data yet, so only the similar-setups rules act.')}
    <div class="bar" style="margin-top:8px"><span style="width:${pctMem}%;background:#22d3ee"></span></div>
    <span class="dim">${t.memory} finished setups in memory (acts from ${t.need}) · skipped ${t.skipped} setup${t.skipped === 1 ? '' : 's'} memory says lose</span></div>`;
  const m = t.model;
  const modelBox = !m ? '' : `<div><h4>Its model</h4>${m.state === 'checked' ? `<b class="up">checked</b><p>Trained on the older ${m.n_train} setups, it predicted the newer ${m.n_test}
      it never saw ${pct(m.edge * 100)} better than a plain guess.</p>` : m.state === 'learning' ? `<b>learning</b><p>${m.n} of ${m.need} setups before the first check.</p>`
      : `<b class="dim">not trusted</b><p>${esc(m.state)} on newer data it never saw, so it isn't used yet.</p>`}</div>`;
  const learned = t.learned.length ? `<ul style="margin:0;padding-left:18px">${t.learned.slice(0, 10).map(l => `<li>${esc(l.text)} <span class="dim">· since ${dfmt(l.since)}</span></li>`).join('')}</ul>`
    : '<p>Nothing proven yet. A pattern needs 30+ setups, a strict 99% check, and the same result in older and newer data.</p>';
  const top = `<div class="big3"><div><h4>What it has learned</h4>${learned}</div>${modelBox || '<div><h4>Its odds</h4><p>Similar-setups estimate (no model for this bot).</p></div>'}
    <div><h4>Diary</h4>${t.diary.length ? `<ul class="tl">${t.diary.slice(0, 8).map(d => `<li><span class="when" style="min-width:70px">${dfmt(d.t)}</span><span>${esc(d.what)}</span></li>`).join('')}</ul>` : '<p>Nothing yet.</p>'}</div></div>`;
  const cal = t.calibration.map(c => `<tr><td>${c.band}</td><td>${c.n}</td><td>${pct(c.said * 100)}</td><td class="${Math.abs(c.hit - c.said) <= 0.1 ? 'up' : 'down'}">${pct(c.hit * 100)}</td></tr>`);
  const honest = section('Is it honest?', 'when it gave a chance of hitting the target, how often the trade really did',
    table(['it said', 'trades', 'average it said', 'really hit'], cal, 'appears once trades it estimated have closed')
    + (t.brier != null ? `<div class="sub" style="margin-top:8px">Accuracy score (Brier) ${t.brier.toFixed(3)} over ${t.estimated} trades · lower is better · a plain coin-flip guess scores 0.250.</div>` : ''));
  const PV2 = { take: 'good', avoid: 'bad', unclear: 'unclear', few: 'early' };
  const drows = t.decisions.map(d => `<tr><td>${esc(nameOf(d.bot))}</td><td>${esc(d.rule === 'brain' ? 'its brain' : 'its rules')}</td><td style="white-space:normal">${esc(d.what)}</td><td>${d.n}</td>
    <td class="${cls(d.avg)}">${sR(d.avg)}</td><td class="dim">${d.lo == null ? '--' : sR(d.lo) + ' to ' + sR(d.hi)}</td><td><span class="verd ${PV2[d.verdict]}">${esc(d.label)}</span></td></tr>`);
  const decs = section('Did the decisions help?', `every stop/target move, early exit and close "hold" call by any bot, against what would have happened without it · ${t.decisions_total} known`,
    `<div class="plain">Each decision is followed both ways on 1-minute candles: what it did, and what the old stop/target (or closing right then) would have done.
     The difference, in R, is what the decision was worth. The Learned Filter manages its own trades from these.</div>`
    + table(['bot', 'who decided', 'decision', 'times', 'worth on average', 'likely range', 'verdict'], drows, 'appears once the first decisions play out'));
  const curve = section('Learning curve', `${esc(b.name)}'s running average per trade, against Project's (after costs)`, '<div class="pnl" id="brain_curve" style="height:260px"></div>');
  return section(`Brain · ${esc(b.name)}`, coinWord(), stage + top + '<div class="dim" style="font-size:11px;margin:4px 0">memory growing: setups whose outcome is known (taken / skipped)</div><div id="brain_growth" style="height:200px"></div>')
    + honest + decs + curve;
}
function lineChart(el, series) {
  const ch = LightweightCharts.createChart(el, { autoSize: true, layout: { background: { color: 'transparent' }, textColor: '#8b97ab', fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.06)' } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)' }, timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true }, handleScroll: false, handleScale: false });
  charts.push(ch);
  const off = -new Date().getTimezoneOffset() * 60;
  series.forEach(([pts, color, title, prec]) => { const s_ = ch.addLineSeries({ color, lineWidth: 2, title, priceFormat: { type: 'price', precision: prec, minMove: prec ? 0.01 : 1 } });
    const seen = new Set(), data = [];
    pts.forEach(([t, v]) => { let x = Math.floor(t / 1000); while (seen.has(x)) x++; seen.add(x); data.push({ time: x + off, value: v }); });
    s_.setData(data.sort((a, c) => a.time - c.time)); });
  ch.timeScale().fitContent();
}
function drawBrain(b) {
  if (!b) return;
  const t = b.brain_tab, g = $('brain_growth'), c = $('brain_curve');
  if (g) { if (t.growth.length < 2) g.innerHTML = '<div class="empty">The chart fills in as setups play out.</div>';
    else lineChart(g, [[t.growth.map(p => [p[0], p[1]]), '#26d0a5', 'taken', 0], [t.growth.map(p => [p[0], p[2]]), '#a78bfa', 'skipped', 0]]); }
  if (c) { if (t.curve.bot.length < 2 && t.curve.project.length < 2) c.innerHTML = '<div class="empty">Appears after the first closed trades.</div>';
    else lineChart(c, [[t.curve.bot, '#22d3ee', b.name, 2], [t.curve.project, '#94a3b8', 'Project', 2]].filter(x => x[0].length > 1)); }
}

// ---------------- Rules: each bot's settings and results under each version of them ----------------
function rulesView(bots) {
  const fmtv = v => Array.isArray(v) ? v.join(', ') : (v && typeof v === 'object') ? Object.entries(v).map(([k, x]) => `${k}: ${x}`).join(', ') : String(v);
  const cards = bots.map(b => {
    const set = b.settings.map(s => `<tr class="${s.own ? 'own' : ''}"><td>${esc(s.name)}</td><td style="white-space:normal">${esc(fmtv(s.value))}</td></tr>`);
    const ver = b.versions.map(v => `<tr><td>${v.ver ? `<span class="code">${v.ver}</span>${v.current ? ' <span class="up">current</span>' : ''}` : '<span class="dim">before tracking</span>'}</td>
      <td>${v.first_seen ? dfmt(v.first_seen) : '--'}</td><td>${v.trades}</td><td>${v.win_rate == null ? '--' : pct(v.win_rate)}</td><td class="${cls(v.avg_r)}">${sR(v.avg_r)}</td></tr>`);
    return `<div class="card"><h3>${esc(b.name)}</h3><div class="sub">settings version <span class="code">${b.rules_ver || '--'}</span></div>
      ${table(['version', 'since', 'trades', 'win rate', 'avg'], ver, 'no trades yet')}
      <h4 class="dim" style="margin:12px 0 4px">Settings${b.settings.some(s => s.own) ? ' <span style="font-weight:400">· highlighted = this copy\'s own tuning numbers</span>' : ''}</h4>
      ${table(['setting', 'value'], set, 'none')}</div>`; }).join('');
  return section('Rules', 'which settings each bot is running, and its results under each version of them',
    `<div class="plain">Every trade is stamped with a short code for the bot's settings. Change any number in a bot's settings and new trades get a new code,
     so results from before and after a change are never mixed up.</div><div class="cards">${cards}</div>`);
}

// ---------------- Bot detail: one bot's numbers, equity curve, open trades and activity ----------------
function kpis(b) {
  const st = b.stats;
  return `<div class="kpis"><div><b class="${cls(st.pnl)}">${sUsd(st.pnl)}</b><i>closed P&L (${st.return_pct >= 0 ? '+' : ''}${st.return_pct.toFixed(1)}%)</i></div>
    <div><b class="${b.open.length ? cls(b.open_pnl) : ''}">${b.open.length ? sUsd(b.open_pnl) : '--'}</b><i>open P&L now · ${b.open.length} open</i></div>
    <div><b>${st.trades}</b><i>closed trades</i></div><div><b>${st.trades ? pct(st.win_rate) : '--'}</b><i>win rate</i></div>
    <div><b>${pf(st)}</b><i>profit factor</i></div><div><b class="${cls(st.avg_r)}">${st.trades ? sR(st.avg_r) : '--'}</b><i>avg per trade</i></div>
    <div><b class="down">${st.max_drawdown_pct.toFixed(1)}%</b><i>max drawdown</i></div></div>`;
}
function botView(b) {
  const rows = Object.entries(b.by_setup).map(([s, g]) => `<tr><td>${SETUP[s] || s}</td><td>${g.trades}</td><td>${pct(g.win_rate)}</td>
     <td class="${cls(g.avg_r)}">${sR(g.avg_r)}</td><td class="${cls(g.pnl)}">${sUsd(g.pnl)}</td></tr>`);
  const crow = COINS.filter(c => b.by_coin[c]).map(c => { const g = b.by_coin[c]; return `<tr><td>${c}</td><td>${g.trades}</td><td>${pct(g.win_rate)}</td>
     <td class="${cls(g.avg_r)}">${sR(g.avg_r)}</td><td class="${cls(g.pnl)}">${sUsd(g.pnl)}</td></tr>`; });
  const open = b.open.map(x => `<tr class="t" data-b="${b.key}" data-id="${x.id}"><td><b>${x.coin}</b></td><td>${SETUP[x.setup] || x.setup}</td>
     <td class="${x.side === 'long' ? 'up' : 'down'}">${x.side}</td><td>${tfmt(x.entry_time)}</td><td>${pz(x.entry)}</td><td>${pz(x.stop)}</td><td>${pz(x.target)}</td>
     <td>${x.moves ? x.moves + ' move' + (x.moves > 1 ? 's' : '') : '--'}</td>
     <td class="${cls(x.unrealized)} ghost">${x.unrealized == null ? '--' : sUsd(x.unrealized) + ' · ' + sR(x.unrealized_r)}</td></tr>`);
  const ev = (b.events || []).slice().reverse().map(e => `<tr><td class="dim">${tfmt(e.t)}</td><td><b>${e.coin}</b></td><td style="white-space:normal">${esc(e.text)}</td></tr>`);
  return section(esc(b.name), `${esc(b.strat)} · risk ${b.risk_pct}% per trade · equity ${usd(b.equity, 2)}${b.equity_live != null && b.open.length ? ` (${usd(b.equity_live, 2)} counting open trades)` : ''} · ${coinWord()}`,
      `<div style="margin-bottom:10px">${verd(b.stats.confidence)}</div>${brainLine(b)}${kpis(b)}
      <div class="two"><div>${table(['setup', 'trades', 'win rate', 'avg', 'P&L'], rows, 'no closed trades yet')}
      ${crow.length ? '<div style="height:10px"></div>' + table(['coin (all coins)', 'trades', 'win rate', 'avg', 'P&L'], crow, '') : ''}</div>
      <div><div class="dim" style="font-size:11px;margin-bottom:4px">running P&L ($)</div><div class="eq" id="eq_bot"></div></div></div>`)
    + section('Open trades', esc(b.name), table(['coin', 'setup', 'side', 'entered', 'entry', 'stop', 'target', 'adjusted', 'P&L now'], open, 'no open trades'))
    + section('Activity', `${esc(b.name)} · entries, exits, stop/target moves and skipped signals · newest first`, table(['when', 'coin', 'what'], ev, 'nothing yet'));
}
function modelLine(m) {
  if (!m) return '';
  if (m.state === 'checked') return ` <b>Model: checked.</b> Trained on the older ${m.n_train} setups, it predicted the newer ${m.n_test} it never saw
    ${pct(m.edge * 100)} better than a plain guess, so it's trusted (refit on all ${m.n}).`;
  if (m.state === 'learning') return ` Model: learning (${m.n} of ${m.need} setups).`;
  return ` Model: ${esc(m.state)} on newer data it never saw, so it isn't used (the similar-setups rules still are).`;
}
function brainLine(b) {
  const r = b.brain;
  if (!r) return b.key === 'b3' ? '<div class="plain">No brain: Project is the control group and trades on its rules alone.</div>' : '';
  if (!r.ready) return `<div class="plain"><b>Brain: learning.</b> ${r.memory} of ${r.need} finished setups in memory. Until then it only watches and takes every setup its rules allow.</div>`;
  return `<div class="plain"><b>Brain: on.</b> ${r.memory} finished setups in memory. Skipped ${r.skipped} setup${r.skipped === 1 ? '' : 's'} memory says lose;
    banked ${r.exits} trade${r.exits === 1 ? '' : 's'} early (${sR(r.exit_r)} in total).${r.estimated ? ` Its target estimates averaged ${pct(r.avg_p_target * 100)};
    ${pct(r.hit_rate * 100)} of those trades really reached the target.` : ''}${modelLine(r.model)}</div>`;
}
function drawBotEquity(b) {
  const el = $('eq_bot'); if (!el) return;
  if (b.pnl_curve.length < 2) { el.innerHTML = '<div class="empty">appears after the first closed trade</div>'; return; }
  const ch = LightweightCharts.createChart(el, { autoSize: true, layout: { background: { color: 'transparent' }, textColor: '#8b97ab', fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.06)' } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)' }, timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true },
    handleScroll: false, handleScale: false, crosshair: { mode: 0 } });
  charts.push(ch);
  const s = ch.addAreaSeries({ lineColor: colorOf(b.key), topColor: 'rgba(34,211,238,.18)', bottomColor: 'rgba(34,211,238,0)', lineWidth: 2,
    priceFormat: { type: 'price', precision: 0, minMove: 1 } });
  const off = -new Date().getTimezoneOffset() * 60, pts = [], seen = new Set();
  b.pnl_curve.forEach(([t, v]) => { let s_ = Math.floor(t / 1000); while (seen.has(s_)) s_++; seen.add(s_); pts.push({ time: s_ + off, value: v }); });
  s.setData(pts.sort((a, c) => a.time - c.time)); ch.timeScale().fitContent();
}

// ---------------- Trades: every trade, filterable by bot ----------------
function tradesView(bots) {
  const shown = bots.filter(b => tradeBot === 'all' || b.key === tradeBot), rows = [];
  shown.forEach(b => { b.open.forEach(x => rows.push({ b, x, open: true, t: x.entry_time })); b.trades.forEach(x => rows.push({ b, x, open: false, t: x.exit_time })); });
  rows.sort((a, c) => c.t - a.t);
  const capped = shown.some(b => b.trades_total > b.trades.length);
  const html = rows.map(({ b, x, open }) => {
    const pill = open ? '<span class="pill open">OPEN</span>' : x.pnl > 0 ? '<span class="pill win">WIN</span>' : x.why === 'time' && Math.abs(x.r) < 0.1 ? '<span class="pill flat">FLAT</span>' : '<span class="pill loss">LOSS</span>';
    const held = Math.round(((open ? Date.now() : x.exit_time) - x.entry_time) / 60000);
    const why = Object.entries(x.reasons || {}).map(([k, v]) => `${k}: ${v}`).join(' · ');
    return `<tr class="t" data-b="${b.key}" data-id="${x.id}"><td>${esc(b.name)}</td><td><b>${x.coin}</b></td><td>${pill}</td><td>${SETUP[x.setup] || x.setup}</td>
      <td class="${x.side === 'long' ? 'up' : 'down'}">${x.side}</td><td>${tfmt(x.entry_time)}</td><td>${open ? '<span class="dim">open</span>' : tfmt(x.exit_time) + ' · ' + EXIT_SHORT[x.exit_kind || 'other']}</td>
      <td>${held < 60 ? held + 'm' : (held / 60).toFixed(1) + 'h'}</td><td>${pz(x.entry)}</td><td>${open ? `<span class="dim">stop ${pz(x.stop)} · target ${pz(x.target)}</span>` : pz(x.exit)}</td>
      <td class="${cls(open ? x.unrealized_r : x.r)}${open ? ' ghost' : ''}" ${open ? 'title="open: what it would bank closing now"' : ''}>${open ? (x.unrealized_r == null ? '--' : sR(x.unrealized_r)) : sR(x.r)}</td>
      <td class="${cls(open ? x.unrealized : x.pnl)}${open ? ' ghost' : ''}">${open ? (x.unrealized == null ? '--' : sUsd(x.unrealized)) : sUsd(x.pnl)}</td>
      <td class="why" title="${esc(why)}">${esc(why)}</td></tr>`; });
  const chips = [['all', 'All bots'], ...bots.map(b => [b.key, b.name])].map(([k, n]) => `<button data-tb="${k}" class="${k === tradeBot ? 'on' : ''}">${esc(n)}</button>`).join('');
  return `<section><h2>Trades taken <span id="tcount">${rows.length ? `${rows.length} · newest first · click a row for the full story` : ''}${capped ? ' · showing each bot\'s newest 400 closed' : ''}</span></h2>
    <div class="tabs" id="tbtabs">${chips}</div>
    <div class="wrap"><table id="trades">${rows.length ? `<tr><th>bot</th><th>coin</th><th>result</th><th>setup</th><th>side</th><th>entered</th><th>exited</th><th>held</th>
      <th>entry</th><th>exit</th><th>R</th><th>P&L</th><th>why it entered</th></tr>` + html.join('')
      + `<tr><td colspan="13" class="dim" style="white-space:normal">Real trades only. Open trades show their live value in italics. Setups a bot passed on are on <b>Skipped setups</b>.</td></tr>`
      : '<tr><td class="empty">No trades yet - the bots are watching for setups. Trades appear here as soon as they open.</td></tr>'}</table></div></section>`;
}

// ---------------- Skipped setups: what the bot passed on, and what those setups did afterwards ----------------
const RES = { target: 'reached target', stop: 'hit stop', time: 'time limit' };
function skippedView(b) {
  const k = b.skipped, s = k.stats;
  const intro = `<div class="plain">Setups ${esc(b.name)} found but <b>did not trade</b>, followed on 1-minute candles with the same entry, stop, target and time
    limit as a real trade would have had (after fees). No money moved: this shows whether its reasons for skipping helped or hurt.
    ${b.shadows_open ? `${b.shadows_open} skipped setup${b.shadows_open > 1 ? 's are' : ' is'} still being followed.` : ''}</div>`;
  if (!s.n) return section('Skipped setups', `${esc(b.name)} · ${coinWord()}`, intro + '<div class="empty">None finished yet.</div>');
  const head = `<div class="big3" style="grid-template-columns:repeat(4,1fr)">
    <div><h4>Skipped & finished</h4><b>${s.n}</b></div>
    <div><h4>Would have won</h4><b>${pct(s.win_rate)}</b><p>${s.wins} of ${s.n}</p></div>
    <div><h4>Avg would-have</h4><b class="${cls(s.avg_r)}">${sR(s.avg_r)}</b></div>
    <div><h4>Total would-have</h4><b class="${cls(s.total_r)}">${sR(s.total_r)}</b><p>${s.total_r < 0 ? 'skipping them saved this much' : 'skipping them missed this much'}</p></div></div>`;
  const why = k.reasons.map(g => `<tr><td style="white-space:normal">${esc(g.label)}</td><td>${g.n}</td><td>${pct(g.win_rate)}</td>
    <td class="${cls(g.avg_r)}">${sR(g.avg_r)}</td><td class="${cls(g.total_r)}">${sR(g.total_r)}</td>
    <td class="dim">${g.total_r < 0 ? 'this reason saved money' : 'this reason cost money'}</td></tr>`);
  const list = k.rows.map(x => `<tr><td>${tfmt(x.time)}</td><td><b>${x.coin}</b></td><td>${SETUP[x.setup] || x.setup}</td>
    <td class="${x.side === 'long' ? 'up' : 'down'}">${x.side}</td><td style="white-space:normal;max-width:320px" class="dim">${esc(x.skip)}</td>
    <td>${pz(x.entry)} <span class="dim">stop ${pz(x.stop)} · target ${pz(x.target)}</span></td>
    <td>${RES[x.result] || esc(x.result || '')}</td><td class="${cls(x.r)} ghost">${sR(x.r)}</td></tr>`);
  return section('Skipped setups', `${esc(b.name)} · ${coinWord()} · not real trades`, intro + head
      + '<h4 class="dim" style="margin:4px 0 6px">Why they were skipped, and what that was worth</h4>'
      + table(['reason', 'setups', 'would have won', 'avg', 'total', ''], why, '')
      + `<h4 class="dim" style="margin:16px 0 6px">Every skipped setup <span style="font-weight:400">· newest first${k.total > k.rows.length ? ` · newest ${k.rows.length} of ${k.total}` : ''}</span></h4>`
      + table(['found', 'coin', 'setup', 'side', 'why skipped', 'plan', 'what happened', 'would-have R'], list, ''));
}

// ---------------- page ----------------
function go(v, extra) { view = v; store('dashView', v); if (extra) extra(); render(); window.scrollTo({ top: 0 }); }
function render() {
  if (!data) return;
  const bots = data.bots;
  charts.forEach(c => c.remove()); charts = [];
  $('views').innerHTML = VIEW_GROUPS.map(([g, vs]) => `<div class="grp"><span>${g}</span>${vs.map(([k, n]) =>
    `<button data-v="${k}" class="${k === view ? 'on' : ''}">${n}</button>`).join('')}</div>`).join('');
  $('views').querySelectorAll('button').forEach(b => b.onclick = () => go(b.dataset.v));
  $('ctabs').innerHTML = [['all', 'All coins'], ...COINS.map(c => [c, c])].map(([k, n]) => `<button data-c="${k}" class="${k === ctab ? 'on' : ''}">${n}</button>`).join('');
  $('ctabs').querySelectorAll('button').forEach(b => b.onclick = () => { ctab = b.dataset.c; store('journalCoin', ctab); load(); });
  const bsel = $('bsel');
  bsel.style.display = view === 'bot' || view === 'vs' || view === 'patterns' || view === 'brain' || view === 'skipped' ? '' : 'none';
  const brains = bots.filter(b => b.brain_tab);
  if (!brains.some(b => b.key === brainSel)) brainSel = brains.length ? (brains.find(b => b.key === 'b8') || brains[0]).key : '';
  const clones = bots.filter(b => b.vs);
  if (!bots.some(b => b.key === botSel)) botSel = bots.length ? bots[0].key : '';
  if (!clones.some(b => b.key === vsSel)) vsSel = clones.length ? clones[0].key : '';
  const pickList = view === 'vs' ? clones : view === 'brain' ? brains : bots, picked = view === 'vs' ? vsSel : view === 'brain' ? brainSel : botSel;
  bsel.innerHTML = `<label>${view === 'vs' ? 'Copy' : 'Bot'}</label>` + pickList.map(b => `<button data-k="${b.key}" class="${b.key === picked ? 'on' : ''}">${esc(b.name)}</button>`).join('');
  bsel.querySelectorAll('button').forEach(x => x.onclick = () => { if (view === 'vs') { vsSel = x.dataset.k; store('dashVs', vsSel); } else if (view === 'brain') { brainSel = x.dataset.k; store('dashBrain', brainSel); } else { botSel = x.dataset.k; store('journalTab', botSel); } render(); });
  let html = '';
  if (view === 'overview') html = compare(bots) + pnlChart(bots) + skippedOverview(bots);
  else if (view === 'skipped') html = skippedView(bots.find(b => b.key === botSel));
  else if (view === 'vs') html = clones.length ? vsSummary(clones) + vsDetail(clones.find(b => b.key === vsSel)) : section('Side by side', '', '<div class="empty">No Project copies are running.</div>');
  else if (view === 'exits') html = exitsView(bots);
  else if (view === 'signals') html = signalsView(bots);
  else if (view === 'patterns') html = patternsView(bots.find(b => b.key === botSel));
  else if (view === 'brain') html = brainView(brains.find(b => b.key === brainSel), bots);
  else if (view === 'rules') html = rulesView(bots);
  else if (view === 'bot') html = botView(bots.find(b => b.key === botSel));
  else html = tradesView(bots);
  $('sections').innerHTML = html;
  if (view === 'overview') drawPnl(bots);
  if (view === 'bot') drawBotEquity(bots.find(b => b.key === botSel));
  if (view === 'brain') drawBrain(brains.find(b => b.key === brainSel));
  $('sections').querySelectorAll('tr.cmp[data-k]').forEach(r => r.onclick = () => go('bot', () => { botSel = r.dataset.k; store('journalTab', botSel); }));
  $('sections').querySelectorAll('tr.cmp[data-sk]').forEach(r => r.onclick = () => go('skipped', () => { botSel = r.dataset.sk; store('journalTab', botSel); }));
  $('sections').querySelectorAll('tr.cmp[data-vs]').forEach(r => r.onclick = () => { vsSel = r.dataset.vs; store('dashVs', vsSel); render(); });
  $('sections').querySelectorAll('#pnlchips .chip').forEach(c => c.onclick = () => {
    const k = c.dataset.k; hidden.has(k) ? hidden.delete(k) : hidden.add(k); store('dashHidden', [...hidden]); render(); });
  $('sections').querySelectorAll('#tbtabs button').forEach(b => b.onclick = () => { tradeBot = b.dataset.tb; store('dashTradeBot', tradeBot); render(); });
  $('sections').querySelectorAll('tr.t').forEach(r => r.onclick = () => openTrade(r.dataset.b, r.dataset.id));
}
async function load() {
  const clock = ms => new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
  try {
    data = await getJSON('/api/journal' + (ctab === 'all' ? '' : '?coin=' + ctab)); lastOk = Date.now(); render(); if (openId) openTrade(openId[0], openId[1], true);
    $('updated').textContent = `Updated ${clock(lastOk)} · refreshes every 15 seconds`; $('updated').className = '';
  } catch (e) {
    $('updated').className = 'stale';
    if (!data) $('sections').innerHTML = `<section class="empty">Can't reach the terminal (${esc(e.message)}). Is terminal.py still running?</section>`;
    $('updated').textContent = `Can't reach the terminal - ${data ? 'showing data from ' + clock(lastOk) : 'is terminal.py running?'} · retrying every 15 seconds`;
  }
}
function closeDrawer() { document.body.classList.remove('open'); openId = null; if (detailChart) { detailChart.remove(); detailChart = null; } }
$('dx').onclick = closeDrawer; $('shade').onclick = closeDrawer;
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDrawer(); });
async function openTrade(bk, id, refresh = false) {
  openId = [bk, id];
  let d;
  try { d = await getJSON(`/api/trade?bot=${bk}&id=${encodeURIComponent(id)}`); } catch (e) { $('dbody').innerHTML = `<div class="empty">Couldn't load this trade (${esc(e.message)}).</div>`; document.body.classList.add('open'); return; }
  if (refresh && !d.a.open) return;                      // closed trades don't change - keep the drawer as it is
  const x = d.trade, a = d.a, n = a.numbers, bot = data.bots.find(b => b.key === bk);
  const res = a.open ? '<span class="pill open">OPEN</span>' : n.pnl > 0 ? '<span class="pill win">WIN</span>' : '<span class="pill loss">LOSS</span>';
  const num = (lbl, v) => `<div><b>${v}</b><i>${lbl}</i></div>`;
  $('dbody').innerHTML = `<div class="dh">${res}<h3>${x.coin || 'BTC'} · ${bot ? bot.name : bk}${bot && (SETUP[x.setup] || x.setup).toLowerCase() === bot.name.toLowerCase() ? '' : ' · ' + (SETUP[x.setup] || x.setup)} · <span class="${x.side === 'long' ? 'up' : 'down'}">${x.side.toUpperCase()}</span></h3>
      <span class="dim">${tfmt(x.entry_time)}${a.open ? '' : ' → ' + tfmt(x.exit_time)} · held ${a.duration_min < 60 ? a.duration_min + ' min' : (a.duration_min / 60).toFixed(1) + 'h'}</span></div>
    <div class="verdict">${esc(a.verdict)}</div>${brainBox(x)}
    <div id="tchart"></div>
    <div class="legend"><span><i style="border-color:#e2e8f0"></i>entry</span><span><i style="border-color:#ff5b6b;border-top-style:dashed"></i>stop</span>
      <span><i style="border-color:#26d0a5;border-top-style:dashed"></i>target</span>${a.open ? '' : '<span><i style="border-color:#fbbf24"></i>exit</span>'}
      <span>${a.tf} candles · shaded = while the trade was open · R = what you'd have banked closing there, after fees and slippage</span></div>
    <div class="nums">${num('entry', pz(n.entry))}${num('stop', pz(n.stop))}${num('target', pz(n.target))}${num(a.open ? 'now' : 'exit', a.open ? sR(a.current_r) : pz(n.exit))}
      ${num('result', a.open ? '--' : `<span class="${n.r >= 0 ? 'up' : 'down'}">${sR(n.r)} · ${sUsd(n.pnl)}</span>`)}${num('best point (after costs)', sR(a.mfe_r))}
      ${num('worst point (after costs)', sR(a.mae_r))}${num('planned reward:risk', a.planned_rr.toFixed(2))}
      ${num('size', n.size_btc.toFixed(4) + ' ' + (x.coin || 'BTC'))}${num('amount risked', usd(n.risk_usd, 2))}${num('fees + slippage', usd(n.fees, 2))}
      ${num('stop vs avg 5m candle', a.stop_atr ? a.stop_atr.toFixed(1) + 'x' : '--')}</div>
    <div class="grid2">
      <div class="box good"><h4>What went right</h4><ul>${a.right.map(s => `<li>${esc(s)}</li>`).join('')}</ul></div>
      <div class="box bad"><h4>What went wrong</h4><ul>${a.wrong.map(s => `<li>${esc(s)}</li>`).join('')}</ul></div>
      <div class="box"><h4>Why it entered</h4><div class="kv">${a.entry_reasons.map(r => `<span>${esc(r.label)}</span><span>${esc(r.value)}</span>`).join('') || '<span>no reasons recorded</span>'}</div></div>
      <div class="box"><h4>Why it exited</h4><div class="kv"><span>Exit</span><span>${esc(a.exit_reason)}</span>
        ${a.open ? '' : `<span>Exit price</span><span>${pz(n.exit)}</span><span>Planned target</span><span>${pz(n.target)}</span><span>Planned stop</span><span>${pz(n.stop)}</span>`}</div></div>
    </div>
    <div class="box" style="margin-top:14px"><h4>How it played out</h4><ul class="tl">${a.timeline.map(e => `<li><span class="when">${tfmt(e.t)}</span><span>${esc(e.what)}</span></li>`).join('')}</ul></div>`;
  document.body.classList.add('open');
  drawTrade(x, a);
}
function brainBox(x) {
  const e = x.brain; if (!e) return '';
  if (e.state !== 'ready') return `<div class="plain"><b>The brain's estimate at entry:</b> ${esc(e.text || 'none')}</div>`;
  const rng = r => `${pct(r[0] * 100)}-${pct(r[1] * 100)}`;
  const out = x.why === 'target' ? 'It reached the target.' : x.why === 'stop' ? 'It hit the stop.' : x.exit_time ? 'It closed another way.' : 'Still open.';
  const g = (e.groups_take || []).length || (e.groups_avoid || []).length ? `<div class="sub" style="margin:6px 0 0">${(e.groups_take || []).length ? 'Proven winning conditions: '
    + esc(e.groups_take.join('; ')) + '. ' : ''}${(e.groups_avoid || []).length ? 'Proven losing conditions: ' + esc(e.groups_avoid.join('; ')) + '.' : ''}</div>` : '';
  return `<div class="plain"><b>The brain's estimate at entry</b> (from the ${e.similar} most similar past setups, lucky wins and unlucky losses counted as half):
    <div class="big3" style="margin:8px 0 4px"><div><h4>Reaches target</h4><b class="up">${pct(e.p_target * 100)}</b><p>likely ${rng(e.target_range)}</p></div>
    <div><h4>Hits stop</h4><b class="down">${pct(e.p_stop * 100)}</b><p>likely ${rng(e.stop_range)}</p></div>
    <div><h4>Time limit</h4><b>${pct(e.p_time * 100)}</b><p>average ${sR(e.avg_r)} per trade</p></div></div>
    ${e.p_model != null ? `<div style="margin:2px 0 6px">Its checked model: <b>${pct(e.p_model * 100)}</b> chance of the target, expected <b class="${cls(e.exp_r)}">${sR(e.exp_r)}</b>.</div>` : ''}
    ${e.plan_note ? `<div style="margin:2px 0 6px">Where it entered and exited: ${esc(e.plan_note)}.</div>` : ''}
    <span class="dim">${out} These odds are for review only: they never change the trade's stop or target.</span>${g}</div>`;
}
function drawTrade(x, a) {
  if (detailChart) { detailChart.remove(); detailChart = null; }
  const el = $('tchart'); if (!a.candles.length) { el.innerHTML = '<div class="empty">no candles for this window</div>'; return; }
  const off = -new Date().getTimezoneOffset() * 60;
  const ch = LightweightCharts.createChart(el, { autoSize: true, layout: { background: { color: '#0b111c' }, textColor: '#8b97ab', fontSize: 11 },
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.06)' } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)' }, timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true } });
  detailChart = ch;
  const tIn = x.entry_time, tOut = a.open ? Date.now() : x.exit_time;
  const shade = ch.addHistogramSeries({ priceScaleId: 'shade', color: 'rgba(34,211,238,.07)', priceLineVisible: false, lastValueVisible: false });
  ch.priceScale('shade').applyOptions({ scaleMargins: { top: 0, bottom: 0 }, visible: false });
  const prec = a.numbers.entry >= 5000 ? 0 : a.numbers.entry >= 1 ? 2 : 4;
  const cs = ch.addCandlestickSeries({ upColor: '#26d0a5', downColor: '#ff5b6b', wickUpColor: '#26d0a5', wickDownColor: '#ff5b6b', borderVisible: false,
    priceFormat: { type: 'price', precision: prec, minMove: 1 / 10 ** prec } });
  const tfms = { '1m': 60000, '5m': 300000, '15m': 900000 }[a.tf];
  cs.setData(a.candles.map(c => ({ time: c[0] / 1000 + off, open: c[1], high: c[2], low: c[3], close: c[4] })));
  shade.setData(a.candles.map(c => ({ time: c[0] / 1000 + off, value: (c[0] + tfms > tIn && c[0] <= tOut) ? 1 : 0 })));
  const line = (p, color, title, style) => cs.createPriceLine({ price: p, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title });
  line(a.numbers.entry, '#e2e8f0', 'entry', 0); line(a.numbers.stop, '#ff5b6b', 'stop', 2); line(a.numbers.target, '#26d0a5', 'target', 2);
  if (!a.open) line(a.numbers.exit, '#fbbf24', 'exit', 0);
  const at = ms => { let best = null; for (const c of a.candles) if (c[0] <= ms) best = c[0]; return (best ?? a.candles[0][0]) / 1000 + off; };
  const L = x.side === 'long';
  const marks = [{ time: at(tIn), position: L ? 'belowBar' : 'aboveBar', shape: L ? 'arrowUp' : 'arrowDown', color: L ? '#26d0a5' : '#ff5b6b', text: 'entry' }];
  const nearExit = !a.open && Math.abs(a.mfe_time - x.exit_time) <= 2 * tfms;
  if (a.best_move > 0 && !nearExit) marks.push({ time: at(a.mfe_time), position: L ? 'aboveBar' : 'belowBar', shape: 'circle', color: '#22d3ee', text: `best ${sR(a.mfe_r)}` });
  if (!a.open) marks.push({ time: at(x.exit_time), position: L ? 'aboveBar' : 'belowBar', shape: 'square', color: '#fbbf24', text: `exit ${sR(x.r)}` });
  cs.setMarkers(marks.sort((p, q) => p.time - q.time));
  ch.timeScale().fitContent();
}
load(); setInterval(load, 15000);
</script></body></html>"""
