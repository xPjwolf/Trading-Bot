"""
journal.py - the Trade Journal page for the terminal (open http://127.0.0.1:8765/journal, or the "Trade journal"
button in the terminal's top bar).

For every paper trade it shows why the bot entered, why it exited, how price moved while the trade was open
(best and worst point, how fast), what happened right after, and a plain-language list of what went right and
what went wrong. That list comes from fixed rules (below), not guesswork, so the same trade always gets the
same notes.
"""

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


JOURNAL_PAGE = r"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Trade journal · crypto terminal</title>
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
.kpis { display:grid; grid-template-columns:repeat(6,1fr); gap:10px; margin-bottom:12px; }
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
</style></head><body>
<h1>Paper bots · <b>trade journal</b></h1>
<div class="lead">Every paper trade the bots have taken, across BTC, ETH, SOL and ZEC (each bot trades all four from one account). Click any trade to see why it was entered, how it played out, why it closed,
and what went right or wrong. Notes come from fixed rules (best/worst point reached, how fast, stop distance vs normal candle size,
what price did after the exit), so the same trade always gets the same notes. Refreshes every 15 seconds.</div>
<div class="tabs" id="tabs"></div>
<div class="tabs" id="ctabs"></div>
<div id="sections"></div>
<section><h2>Trades <span id="tcount"></span></h2><div style="overflow-x:auto"><table id="trades"></table></div></section>
<div id="shade"></div>
<div id="drawer"><button class="x" id="dx" title="close">×</button><div id="dbody"></div></div>
<script>
const $ = id => document.getElementById(id);
const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const tfmt = ms => { const d = new Date(ms); let h = d.getHours(), m = String(d.getMinutes()).padStart(2, '0');
  const ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12; return `${MON[d.getMonth()]} ${d.getDate()} ${h}:${m} ${ap}`; };
const usd = (v, d = 0) => v == null ? '--' : '$' + Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d });
const pz = v => v == null ? '--' : usd(v, Math.abs(v) >= 5000 ? 0 : Math.abs(v) >= 1 ? 2 : 4);   // a price, in sensible precision
const sUsd = v => (v >= 0 ? '+' : '-') + usd(Math.abs(v), 2);
const sR = v => v == null ? '--' : (v >= 0 ? '+' : '') + v.toFixed(2) + 'R';
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const SETUP = { SWEEP: 'Sweep & reversal', FVG: 'Wall-backed FVG', VWAP: 'VWAP reversion', REVERSAL: 'Reaction reversal', CONTINUATION: 'Trend continuation' };
async function getJSON(u) { const r = await fetch(u, { cache: 'no-store' }); if (!r.ok) throw new Error(r.status); return r.json(); }
let data = null, tab = localStorage.getItem('journalTab') || 'all', eqCharts = {}, detailChart = null, openId = null;
let ctab = localStorage.getItem('journalCoin') || 'all';
const COINS = ['BTC', 'ETH', 'SOL', 'ZEC'];

function kpis(b) {
  const st = b.stats, ret = (b.equity / b.start - 1) * 100;
  const pf = st.profit_factor === null || st.profit_factor === undefined ? '--' : (st.profit_factor > 1e9 ? '∞' : st.profit_factor.toFixed(2));
  return `<div class="kpis"><div><b class="${ret >= 0 ? 'up' : 'down'}">${ret >= 0 ? '+' : ''}${ret.toFixed(1)}%</b><i>return (${sUsd(b.equity - b.start)})</i></div>
    <div><b>${st.trades}</b><i>closed trades · ${b.open.length} open</i></div><div><b>${st.trades ? st.win_rate.toFixed(0) + '%' : '--'}</b><i>win rate</i></div>
    <div><b>${pf}</b><i>profit factor</i></div><div><b>${st.trades ? sR(st.avg_r) : '--'}</b><i>avg per trade</i></div>
    <div><b class="down">${st.max_drawdown_pct.toFixed(1)}%</b><i>max drawdown</i></div></div>`;
}
function section(b) {
  const rows = Object.entries(b.by_setup).map(([s, g]) => `<tr><td>${SETUP[s] || s}</td><td>${g.trades}</td><td>${g.win_rate.toFixed(0)}%</td>
     <td class="${g.avg_r >= 0 ? 'up' : 'down'}">${sR(g.avg_r)}</td><td class="${g.pnl >= 0 ? 'up' : 'down'}">${sUsd(g.pnl)}</td></tr>`).join('');
  const warn = b.stats.trades && b.stats.trades < 30 ? `<div class="sub" style="color:#fcd34d">Only ${b.stats.trades} closed trades - too few to judge the strategy yet.</div>` : '';
  const crow = COINS.filter(c => b.by_coin[c]).map(c => { const g = b.by_coin[c]; return `<tr><td>${c}</td><td>${g.trades}</td><td>${g.win_rate.toFixed(0)}%</td>
     <td class="${g.avg_r >= 0 ? 'up' : 'down'}">${sR(g.avg_r)}</td><td class="${g.pnl >= 0 ? 'up' : 'down'}">${sUsd(g.pnl)}</td></tr>`; }).join('');
  return `<section><h2>${b.name} <span>${b.strat} · risk ${b.risk_pct}% per trade · equity ${usd(b.equity, 2)}</span></h2>${warn}${kpis(b)}
    <div class="two"><div><table class="small"><tr><th>setup</th><th>trades</th><th>win rate</th><th>avg</th><th>P&L</th></tr>
    ${rows || '<tr><td colspan="5" class="dim">no closed trades yet</td></tr>'}</table>
    ${crow ? `<table class="small"><tr><th>coin</th><th>trades</th><th>win rate</th><th>avg</th><th>P&L</th></tr>${crow}</table>` : ''}</div>
    <div class="eq" id="eq_${b.key}"></div></div></section>`;
}
function compare(bots) {              // the experiment at a glance: every bot side by side
  const pf = st => st.profit_factor === null || st.profit_factor === undefined ? '--' : (st.profit_factor > 1e9 ? '∞' : st.profit_factor.toFixed(2));
  const rows = bots.map(b => { const st = b.stats, ret = (b.equity / b.start - 1) * 100; return `<tr class="cmp" data-k="${b.key}" style="cursor:pointer">
    <td><b>${esc(b.name)}</b><br><span class="dim" style="white-space:normal">${esc(b.strat)}</span></td>
    <td class="${ret >= 0 ? 'up' : 'down'}">${ret >= 0 ? '+' : ''}${ret.toFixed(1)}%</td><td>${st.trades}</td><td>${b.open.length}</td>
    <td>${st.trades ? st.win_rate.toFixed(0) + '%' : '--'}</td><td class="${st.avg_r >= 0 ? 'up' : 'down'}">${st.trades ? sR(st.avg_r) : '--'}</td>
    <td>${pf(st)}</td><td class="down">${st.max_drawdown_pct.toFixed(1)}%</td></tr>`; }).join('');
  return `<section><h2>Compare bots <span>each bot has its own $10,000 paper account · Project is the control group for its copies · click a row for details</span></h2>
    <table><tr><th>bot</th><th>return</th><th>closed</th><th>open</th><th>win rate</th><th>avg per trade</th><th>profit factor</th><th>max drawdown</th></tr>${rows}</table></section>`;
}
function activity(b, coinOk) {        // everything the bot did: entries, exits, stop/target moves, skipped signals
  if (!b) return '';
  const ev = (b.events || []).filter(coinOk).slice().reverse();
  return `<section><h2>Activity <span>${esc(b.name)} · entries, exits, stop/target moves and skipped signals · newest first</span></h2>
    <table>${ev.length ? ev.map(e => `<tr><td class="dim">${tfmt(e.t)}</td><td><b>${e.coin}</b></td><td style="white-space:normal">${esc(e.text)}</td></tr>`).join('')
      : '<tr><td class="empty">nothing yet</td></tr>'}</table></section>`;
}
function drawEquity(b) {
  const el = $('eq_' + b.key); if (!el) return;
  if (b.curve.length < 2) { el.innerHTML = '<div class="empty">equity curve appears after the first closed trade</div>'; return; }
  const ch = LightweightCharts.createChart(el, { autoSize: true, layout: { background: { color: 'transparent' }, textColor: '#8b97ab', fontSize: 11, attributionLogo: false },
    grid: { vertLines: { color: 'rgba(148,163,184,.05)' }, horzLines: { color: 'rgba(148,163,184,.06)' } },
    rightPriceScale: { borderColor: 'rgba(148,163,184,.12)' }, timeScale: { borderColor: 'rgba(148,163,184,.12)', timeVisible: true },
    handleScroll: false, handleScale: false, crosshair: { mode: 0 } });
  const s = ch.addAreaSeries({ lineColor: '#22d3ee', topColor: 'rgba(34,211,238,.18)', bottomColor: 'rgba(34,211,238,0)', lineWidth: 2,
    priceFormat: { type: 'price', precision: 0, minMove: 1 } });
  const pts = [], seen = new Set();
  b.curve.forEach(([t, v]) => { let s_ = Math.floor(t / 1000); while (seen.has(s_)) s_++; seen.add(s_); pts.push({ time: s_ - new Date().getTimezoneOffset() * 60, value: v }); });
  s.setData(pts.sort((a, c) => a.time - c.time)); ch.timeScale().fitContent(); eqCharts[b.key] = ch;
}
function render() {
  const bots = data.bots;
  $('tabs').innerHTML = [['all', 'All bots'], ...bots.map(b => [b.key, b.name])].map(([k, n]) =>
    `<button data-k="${k}" class="${k === tab ? 'on' : ''}">${n}</button>`).join('');
  $('tabs').querySelectorAll('button').forEach(b => b.onclick = () => { tab = b.dataset.k; localStorage.setItem('journalTab', tab); render(); });
  $('ctabs').innerHTML = [['all', 'All coins'], ...COINS.map(c => [c, c])].map(([k, n]) =>
    `<button data-c="${k}" class="${k === ctab ? 'on' : ''}">${n}</button>`).join('');
  $('ctabs').querySelectorAll('button').forEach(b => b.onclick = () => { ctab = b.dataset.c; localStorage.setItem('journalCoin', ctab); render(); });
  const coinOk = x => ctab === 'all' || (x.coin || 'BTC') === ctab;
  Object.values(eqCharts).forEach(c => c.remove()); eqCharts = {};
  const shown = bots.filter(b => tab === 'all' || b.key === tab);
  $('sections').innerHTML = (tab === 'all' ? compare(bots) : '') + shown.map(section).join('') + (tab === 'all' ? '' : activity(shown[0], coinOk));
  shown.forEach(drawEquity);
  $('sections').querySelectorAll('tr.cmp').forEach(r => r.onclick = () => { tab = r.dataset.k; localStorage.setItem('journalTab', tab); render(); window.scrollTo({ top: 0 }); });
  const rows = [];
  shown.forEach(b => {
    b.open.filter(coinOk).forEach(x => rows.push({ b, x, open: true, t: x.entry_time }));
    b.trades.filter(coinOk).forEach(x => rows.push({ b, x, open: false, t: x.exit_time }));
  });
  rows.sort((a, c) => c.t - a.t);
  $('tcount').textContent = rows.length ? `${rows.length} · newest first · click a row for the full story` : '';
  $('trades').innerHTML = rows.length ? `<tr><th>bot</th><th>coin</th><th>result</th><th>setup</th><th>side</th><th>entered</th><th>exited</th><th>held</th>
      <th>entry</th><th>exit</th><th>R</th><th>P&L</th><th>why it entered</th></tr>` + rows.map(({ b, x, open }) => {
      const pill = open ? '<span class="pill open">OPEN</span>' : x.pnl > 0 ? '<span class="pill win">WIN</span>' : x.why === 'time' && Math.abs(x.r) < 0.1 ? '<span class="pill flat">FLAT</span>' : '<span class="pill loss">LOSS</span>';
      const held = Math.round(((open ? Date.now() : x.exit_time) - x.entry_time) / 60000);
      const why = Object.entries(x.reasons || {}).map(([k, v]) => `${k}: ${v}`).join(' · ');
      return `<tr class="t" data-b="${b.key}" data-id="${x.id}"><td>${b.name}</td><td><b>${x.coin || 'BTC'}</b></td><td>${pill}</td><td>${SETUP[x.setup] || x.setup}</td>
        <td class="${x.side === 'long' ? 'up' : 'down'}">${x.side}</td><td>${tfmt(x.entry_time)}</td><td>${open ? '<span class="dim">open</span>' : tfmt(x.exit_time) + ' · ' + x.why}</td>
        <td>${held < 60 ? held + 'm' : (held / 60).toFixed(1) + 'h'}</td><td>${pz(x.entry)}</td><td>${open ? `<span class="dim">stop ${pz(x.stop)} · target ${pz(x.target)}</span>` : pz(x.exit)}</td>
        <td class="${open ? '' : x.r >= 0 ? 'up' : 'down'}">${open ? '--' : sR(x.r)}</td><td class="${open ? '' : x.pnl >= 0 ? 'up' : 'down'}">${open ? '--' : sUsd(x.pnl)}</td>
        <td class="why" title="${esc(why)}">${esc(why)}</td></tr>`; }).join('')
    : '<tr><td class="empty">No trades yet - the bots are watching for setups. Trades appear here as soon as they open.</td></tr>';
  $('trades').querySelectorAll('tr.t').forEach(r => r.onclick = () => openTrade(r.dataset.b, r.dataset.id));
}
async function load() {
  try { data = await getJSON('/api/journal'); render(); if (openId) openTrade(openId[0], openId[1], true); }
  catch (e) { $('sections').innerHTML = `<section class="empty">Can't reach the terminal (${esc(e.message)}). Is terminal.py still running?</section>`; }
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
    <div class="verdict">${esc(a.verdict)}</div>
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
