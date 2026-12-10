"""
backtest.py - test the bots' rules on the data your terminal has recorded.

Usage:
    Double-click this file, or run:  python backtest.py
    It reads the data/ folder (no internet needed), runs the strategies, and opens backtest_report.html.

Both bots trade BTC, ETH, SOL and ZEC from ONE account, exactly like the live terminal: every coin with saved
candles is stepped through time together, and the account-wide limits (max open trades, one trade per
coin+setup+direction, total exposure <= max leverage x equity) apply across coins.

PROJECT (project.py) - reaction reversals + trend continuation, learned RSI timing + delta. Two versions:
    WITH DELTA  - exactly the live rules. Only as far back as your saved 5m futures volume (delta).
    PRICE ONLY  - delta check skipped, everything else the same. The whole 5m candle history (~60 days).
The version with more trades is also run with the range-mode percentage fixed at 50/60/70/80/90%, to compare
against the learned one.

VWAP REVERSION (strategy_vwap.py) only needs candles, so it is tested on the whole 5m history.

Trades enter at the next 5m candle's open after a signal, pay fees + slippage both ways (see CONFIG in
strategy.py), and if a candle touches both the stop and the target it is counted as a stop.
"""

import json
import sys
import traceback
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

try:
    import numpy as np
    import pandas as pd
except ImportError as e:
    raise ImportError("A library this script needs is not installed ({}). Install the pinned versions with: "
                      "python -m pip install -r requirements.txt -c constraints.txt".format(e.name or e)) from None

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import strategy as S          # noqa: E402  (shared engine)
import strategy_vwap as V     # noqa: E402  (VWAP Reversion rules)
import project as P           # noqa: E402  (Project rules)
import rsi_timing as RT       # noqa: E402  (Project's learned RSI timing)
import coins as CN            # noqa: E402  (coin list)

DATA = HERE / "data"
M5 = 300_000


# ---------------- loading what the terminal recorded ----------------

def load_candles(tf, exchange="coinbase", symbol="BTC-USD", coin=None):
    if coin:
        symbol = CN.COINS[coin]["symbol"].replace("/", "-")
    p = DATA / f"{exchange}_{symbol}_{tf}.parquet"
    if not p.exists():
        raise SystemExit(f"Missing {p.name} - run the terminal (or fetch_candles.py) first so candles get saved.")
    return pd.read_parquet(p).sort_values("timestamp").reset_index(drop=True)


def load_futures(coin="BTC"):
    """(delta by 5m candle, funding list) from the saved Coinalyze data, if any."""
    try:
        import open_interest as oi
    except Exception:
        return {}, []
    delta = {t: 2 * bv - v for t, v, bv in oi.volume_series("5m", coin)}
    funding = [tuple(x) for x in oi.funding_series("5m", coin)]
    return delta, funding


def load_coin(coin):
    """Everything one coin needs, or None if its candles haven't been saved yet."""
    try:
        frames = {tf: load_candles(tf, coin=coin) for tf in ("5m", "15m", "1h", "4h")}
    except SystemExit:
        return None
    try:
        frames["30m"] = load_candles("30m", coin=coin)
    except SystemExit:
        pass                                              # 30m missing on older installs - learned without it
    delta, funding = load_futures(coin)
    return dict(frames=frames, delta=delta, funding=funding)


def avg_bins(raw, bin_ms):
    """Same 5-minute averaging the terminal uses for its heatmap."""
    if raw.empty:
        return pd.DataFrame(columns=["t", "price", "size", "mid"])
    r = raw.assign(t=raw["ts"] // bin_ms * bin_ms)
    snaps = r.groupby("t")["ts"].nunique().rename("n")
    out = r.groupby(["t", "price"], observed=True)["size"].sum().reset_index().join(snaps, on="t")
    out["size"] = out["size"] / out["n"]
    return out.drop(columns="n")


def load_book():
    """Order book history (all exchanges added together) as {5m start ms: (prices, sizes)}."""
    root = DATA / "orderbook"
    if not root.exists():
        return {}, []
    frames, exchanges = [], []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.name.endswith("_5m"):
            continue
        exchanges.append(folder.name.split("_")[0])
        roll = folder.parent / (folder.name + "_5m")
        for f in sorted(folder.glob("*.parquet")):
            rf = roll / f.name
            try:
                part = pd.read_parquet(rf) if rf.exists() else avg_bins(pd.read_parquet(f), M5)
                frames.append(part[["t", "price", "size"]])
            except Exception as e:
                print(f"  (skipped {f.name}: {e})")
    if not frames:
        return {}, exchanges
    df = pd.concat(frames, ignore_index=True).groupby(["t", "price"])["size"].sum().reset_index()
    book = {int(t): (g["price"].to_numpy(), g["size"].to_numpy()) for t, g in df.groupby("t")}
    return book, exchanges


def make_book_at(book, bucket):
    cache = {}

    def book_at(t, price):
        key = (t, round(price, -1))
        if key in cache:
            return cache[key]
        snap = book.get(int(t))
        if snap is None:
            cache[key] = None
            return None
        prices, sizes = snap
        side = np.where(prices + bucket / 2 < price, "bid", "ask")   # below price = bids, above = asks
        res = list(zip(side.tolist(), prices.astype(float).tolist(), sizes.astype(float).tolist()))
        cache[key] = res
        return res
    return book_at


# ---------------- running ----------------

def run_multi(ctxs, start_t, equity=10_000.0, cfg=None, setups=("FVG", "SWEEP")):
    """One account, several coins: every coin's 5m candles are walked in time order together."""
    bk = S.Book(equity, cfg or S.CONFIG, setups)
    order = [c for c in CN.ORDER if c in ctxs]
    times = sorted(set().union(*[set(int(t) for t in ctxs[c].t5 if t >= start_t) for c in order])) if order else []
    pos = {c: {int(t): j for j, t in enumerate(ctxs[c].t5)} for c in order}
    pending = {c: [] for c in order}
    signals = 0
    for t in times:
        for c in order:
            j = pos[c].get(t)
            if j is None:
                continue
            ctx = ctxs[c]
            for sig in pending[c]:                        # enter at this candle's open
                if bk.can_open(sig, c):
                    bk.enter(sig, float(ctx.o[j]), t, c)
            pending[c] = []
            bk.on_candle(t + M5, float(ctx.h[j]), float(ctx.l[j]), float(ctx.c[j]), c)
            if j < len(ctx.t5) - 1:
                pending[c] = ctx.evaluate(j)
                signals += len(pending[c])
    for p_ in list(bk.open):                              # close anything still open at the end
        ctx = ctxs[S.coin_of(p_)]
        bk.exit(p_, float(ctx.c[-1]), int(ctx.t5[-1]) + M5, "end of data")
    return bk, signals


def run(ctx, start_i, equity=10_000.0, cfg=None, setups=("FVG", "SWEEP")):
    bk = S.Book(equity, cfg or S.CONFIG, setups)
    pending = []
    n = len(ctx.t5)
    signals = 0
    ctx.blocked_total = 0
    for j in range(start_i, n):
        t0 = int(ctx.t5[j])
        for sig in pending:                               # enter at this candle's open
            if bk.can_open(sig):
                bk.enter(sig, float(ctx.o[j]), t0)
        pending = []
        bk.on_candle(t0 + M5, float(ctx.h[j]), float(ctx.l[j]), float(ctx.c[j]))
        if j < n - 1:
            pending = ctx.evaluate(j)
            signals += len(pending)
            ctx.blocked_total += len(getattr(ctx, "blocked", []))
    for pos in list(bk.open):                             # close anything still open at the end
        bk.exit(pos, float(ctx.c[-1]), int(ctx.t5[-1]) + M5, "end of data")
    return bk, signals


def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%b %d %I:%M %p")


def main():
    print("Loading recorded data...")
    data = {}
    for coin in CN.ORDER:
        d = load_coin(coin)
        if d is None:
            print(f"  {coin}: no saved candles yet - skipped (run the terminal for a while first)")
            continue
        t5 = d["frames"]["5m"]["timestamp"].to_numpy()
        data[coin] = d
        print(f"  {coin}: 5m candles {len(t5):,} ({fmt_time(int(t5[0]))} -> {fmt_time(int(t5[-1]))}) | "
              f"futures delta: {len(d['delta']):,} candles")
    if not data:
        raise SystemExit("No saved candles found - run the terminal first.")
    first_t = max(int(d["frames"]["5m"]["timestamp"].iloc[0]) for d in data.values()) if len(data) == 1 else \
        min(int(d["frames"]["5m"]["timestamp"].iloc[0]) for d in data.values())
    last_t = max(int(d["frames"]["5m"]["timestamp"].iloc[-1]) for d in data.values())
    coins_txt = "+".join(data)

    deltas = [min(d["delta"]) for d in data.values() if d["delta"]]
    variants = []
    if deltas:
        variants.append(("WITH DELTA", "live rules: reaction + 5m close + learned RSI turn + delta", min(deltas), dict(use_delta=True)))
    variants.append(("PRICE ONLY", "delta check skipped - reaction + 5m close + learned RSI turn", first_t + 2 * S.D,
                     dict(use_delta=False)))

    def run_project(flags, start_t, tcfg):
        ctxs, tms = {}, {}
        for coin, d in data.items():
            f = d["frames"]
            tms[coin] = RT.RsiTiming({k: f[k] for k in ("15m", "30m", "1h", "4h") if k in f}, tcfg)
            ctxs[coin] = P.Context(f["5m"], f["15m"], f["1h"], f["4h"], delta=d["delta"], timing=tms[coin], armed={}, **flags)
        bk, signals = run_multi(ctxs, start_t, cfg=P.CONFIG, setups=P.SETUPS)
        return tms, bk, signals

    results, sweep, runs = [], [], {}
    for name, desc, start_t, flags in variants:
        if start_t >= last_t - S.D / 4:
            print(f"\nPROJECT · {name}: not enough data yet")
            continue
        print(f"\nPROJECT · {name} ({desc}) on {coins_txt}: {fmt_time(start_t)} -> {fmt_time(last_t)}")
        tms, bk, signals = run_project(flags, start_t, {})
        st = bk.stats()
        print(f"  {signals} signals -> {st['trades']} trades | win rate {st['win_rate']:.0f}% | avg {st['avg_r']:+.2f}R | "
              f"P&L ${st['pnl']:,.0f} ({st['return_pct']:+.1f}%) | max drawdown {st['max_drawdown_pct']:.1f}%")
        for c, g in st["by_coin"].items():
            print(f"     {c}: {g['trades']} trades, avg {g['avg_r']:+.2f}R, P&L ${g['pnl']:,.0f}")
        runs[name] = (flags, start_t, st, tms, bk)
        results.append(dict(name=f"PROJECT · {name}", desc=f"{desc} · {coins_txt}, one account", days=(last_t - start_t) / S.D,
                            start=start_t, end=last_t, stats=st, trades=bk.closed, signals=signals, setups=P.SETUPS))
    sweep_name = max(runs, key=lambda k: runs[k][2]["trades"]) if runs else None
    if sweep_name:
        flags, start_t, st, tms, bk = runs[sweep_name]
        in_range = sum(1 for x in bk.closed if x["reasons"].get("mode") == "RANGE")
        btc_tm = tms.get("BTC") or next(iter(tms.values()))
        sweep.append(dict(label="learned %", stats=st, blocked=0, in_range=in_range,
                          factor_note=f"BTC {btc_tm.range_factor(last_t)[0]:.0%} now - {btc_tm.range_factor(last_t)[1]}"))
        print(f"\nPROJECT · range-mode percentage comparison on {sweep_name} (all coins, one account)")
        for f in (0.5, 0.6, 0.7, 0.8, 0.9):
            _, bk2, _ = run_project(flags, start_t, dict(range_factor=f, range_factor_learn=False))
            st2 = bk2.stats()
            ir = sum(1 for x in bk2.closed if x["reasons"].get("mode") == "RANGE")
            print(f"  fixed {int(f * 100)}%: {st2['trades']} trades ({ir} in range mode) | avg {st2['avg_r']:+.2f}R | P&L ${st2['pnl']:,.0f}")
            sweep.append(dict(label=f"fixed {int(f * 100)}%", stats=st2, blocked=0, in_range=ir, factor_note=""))

    # ---- VWAP Reversion (needs only candles, so it uses each coin's whole 5m history) ----
    start_t = first_t + S.D
    print(f"\nVWAP REVERSION on {coins_txt}: {fmt_time(start_t)} -> {fmt_time(last_t)}")
    bk, signals = run_multi({c: V.Context(d["frames"]["5m"]) for c, d in data.items()}, start_t, cfg=V.CONFIG, setups=V.SETUPS)
    st = bk.stats()
    print(f"  {signals} signals -> {st['trades']} trades | win rate {st['win_rate']:.0f}% | "
          f"P&L ${st['pnl']:,.0f} ({st['return_pct']:+.1f}%) | max drawdown {st['max_drawdown_pct']:.1f}%")
    for c, g in st["by_coin"].items():
        print(f"     {c}: {g['trades']} trades, avg {g['avg_r']:+.2f}R, P&L ${g['pnl']:,.0f}")
    results.append(dict(name="VWAP REVERSION", desc=f"daily VWAP ±2σ rejection + RSI, target VWAP · {coins_txt}, one account",
                        days=(last_t - start_t) / S.D, start=start_t, end=last_t,
                        stats=st, trades=bk.closed, signals=signals, setups=V.SETUPS))

    # ---- outputs ----
    rows = []
    for r in results:
        for x in r["trades"]:
            rows.append(dict(version=r["name"], coin=S.coin_of(x), setup=x["setup"], side=x["side"],
                             entry_time=fmt_time(x["entry_time"]), exit_time=fmt_time(x["exit_time"]), entry=round(x["entry"], 4),
                             stop=round(x["stop"], 4), target=round(x["target"], 4), exit=round(x["exit"], 4), why=x["why"],
                             qty=round(x["qty"], 6), pnl=round(x["pnl"], 2), r=round(x["r"], 2), fees=round(x["fees"], 2),
                             reasons=json.dumps(x["reasons"])))
    pd.DataFrame(rows).to_csv(HERE / "backtest_trades.csv", index=False)
    out = HERE / "backtest_report.html"
    out.write_text(report(results, sweep, sweep_name), encoding="utf-8")
    print(f"\nReport: {out.name}   Trades: backtest_trades.csv")
    try:
        if "--no-browser" not in sys.argv:
            webbrowser.open(out.as_uri())
    except Exception:
        pass


def report(results, sweep=(), sweep_name=None):
    cfg = S.CONFIG
    sweep_html = ""
    if sweep:
        ranked = [x for x in sweep if x["label"].startswith("fixed") and x["stats"]["trades"] >= 30]
        best = max(ranked, key=lambda x: x["stats"]["avg_r"])["label"] if ranked else None
        trs = "".join(
            f"<tr><td>{x['label']}{' ★' if x['label'] == best else ''}</td><td>{x['stats']['trades']}</td><td>{x['in_range']}</td>"
            f"<td></td><td>{x['stats']['win_rate']:.0f}%</td><td>{x['stats']['avg_r']:+.2f}R</td>"
            f"<td class='{'up' if x['stats']['pnl'] >= 0 else 'down'}'>{x['stats']['return_pct']:+.1f}%</td>"
            f"<td class='down'>{x['stats']['max_drawdown_pct']:.1f}%</td><td class='dim'>{x['factor_note']}</td></tr>" for x in sweep)
        note = (f"Best fixed range percentage by average result per trade: <b>{best}</b>." if best else
                "No fixed percentage has 30+ trades yet, so none can be called best - keep recording.")
        sweep_html = f"""<section><h2>Project · range-mode percentage comparison <span>on the {sweep_name} version - same rules, only the range percentage changes</span></h2>
        <div class='sub'>{note} Judge by avg R and drawdown, not win rate; under 30 trades the differences are mostly noise.</div>
        <table><tr><th>version</th><th>trades</th><th>in range mode</th><th></th><th>win rate</th><th>avg</th><th>return</th>
        <th>max drawdown</th><th>note</th></tr>{trs}</table></section>"""

    def card(r):
        st = r["stats"]
        pf = "∞" if st["profit_factor"] == float("inf") else f"{st['profit_factor']:.2f}"
        rows = "".join(f"<tr><td>{s}</td><td>{st[s]['trades']}</td><td>{st[s]['win_rate']:.0f}%</td>"
                       f"<td>{st[s]['avg_r']:+.2f}R</td><td class='{'up' if st[s]['pnl'] >= 0 else 'down'}'>${st[s]['pnl']:,.0f}</td></tr>"
                       for s in r["setups"])
        crow = "".join(f"<tr><td>{c}</td><td>{g['trades']}</td><td>{g['win_rate']:.0f}%</td><td>{g['avg_r']:+.2f}R</td>"
                       f"<td class='{'up' if g['pnl'] >= 0 else 'down'}'>${g['pnl']:,.0f}</td></tr>"
                       for c, g in st.get("by_coin", {}).items())
        rows += f"<tr><th colspan='5' style='padding-top:10px'>by coin</th></tr>{crow}" if crow else ""
        warn = ""
        if st["trades"] < 30:
            warn = f"<div class='warn'>Only {st['trades']} trades over {r['days']:.1f} days - far too few to judge the strategy yet.</div>"
        return f"""<section><h2>{r['name']} <span>{r['desc']}</span></h2>
        <div class='sub'>{fmt_time(r['start'])} → {fmt_time(r['end'])} · {r['days']:.1f} days · {r['signals']} signals</div>{warn}
        <div class='kpis'>
          <div><b class='{'up' if st['pnl'] >= 0 else 'down'}'>{st['return_pct']:+.1f}%</b><i>return (${st['pnl']:,.0f})</i></div>
          <div><b>{st['trades']}</b><i>trades</i></div><div><b>{st['win_rate']:.0f}%</b><i>win rate</i></div>
          <div><b>{pf}</b><i>profit factor</i></div><div><b>{st['avg_r']:+.2f}R</b><i>avg per trade</i></div>
          <div><b class='down'>{st['max_drawdown_pct']:.1f}%</b><i>max drawdown</i></div></div>
        <table class='small'><tr><th>setup</th><th>trades</th><th>win rate</th><th>avg</th><th>P&L</th></tr>{rows}</table>
        <div class='eq' id='eq_{r['name'].replace(' ', '_').replace('·', '')}'></div></section>"""

    eq_js = []
    for r in results:
        if not r["trades"]:
            eq_js.append(f"document.getElementById('eq_{r['name'].replace(' ', '_').replace('·', '')}').innerHTML = "
                         f"\"<div style='color:#7a8699;padding:30px 0;text-align:center'>no trades in this window yet</div>\";")
            continue
        xs = [r["start"]] + [x["exit_time"] for x in r["trades"]]
        ys = [10_000] + [x["equity_after"] for x in r["trades"]]
        eq_js.append(f"Plotly.newPlot('eq_{r['name'].replace(' ', '_').replace('·', '')}', [{{x: {json.dumps(xs)}.map(t => new Date(t)), "
                     f"y: {json.dumps([round(y, 2) for y in ys])}, type: 'scatter', mode: 'lines', line: {{color: '#22d3ee', width: 2, shape: 'hv'}},"
                     f"fill: 'tozeroy', fillcolor: 'rgba(34,211,238,.06)'}}], {{paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',"
                     f"font: {{color: '#8b97ab', size: 11}}, margin: {{l: 60, r: 10, t: 10, b: 30}}, height: 220,"
                     f"yaxis: {{tickprefix: '$', gridcolor: 'rgba(148,163,184,.08)'}}, xaxis: {{gridcolor: 'rgba(148,163,184,.05)'}}}},"
                     f"{{displayModeBar: false, responsive: true}});")
    trade_rows = ""
    for r in results:
        for x in sorted(r["trades"], key=lambda x: -x["entry_time"])[:60]:
            pz = (lambda v: f"${v:,.0f}" if v >= 5000 else f"${v:,.2f}")
            trade_rows += (f"<tr><td>{r['name']}</td><td><b>{S.coin_of(x)}</b> {x['setup']}</td><td class='{'up' if x['side'] == 'long' else 'down'}'>{x['side']}</td>"
                           f"<td>{fmt_time(x['entry_time'])}</td><td>{pz(x['entry'])}</td><td>{pz(x['stop'])}</td><td>{pz(x['target'])}</td>"
                           f"<td>{x['why']}</td><td class='{'up' if x['pnl'] >= 0 else 'down'}'>{x['r']:+.2f}R</td>"
                           f"<td class='dim'>{', '.join(f'{k}: {v}' for k, v in x['reasons'].items())}</td></tr>")
    return f"""<!DOCTYPE html><html><head><meta charset='utf-8'><title>Backtest report</title>
<script src='https://cdn.jsdelivr.net/npm/plotly.js-dist-min@2.35.2/plotly.min.js'></script>
<style>body{{margin:0;background:radial-gradient(1000px 600px at 50% -10%,#0c1424,#05070d 60%);color:#e2e8f0;font:13px/1.5 Inter,system-ui,sans-serif;padding:28px}}
h1{{margin:0 0 4px;font-size:22px}} h1 b{{background:linear-gradient(90deg,#22d3ee,#a78bfa);-webkit-background-clip:text;color:transparent}}
.lead{{color:#7a8699;margin-bottom:22px;max-width:900px}} section{{background:rgba(12,16,26,.72);border:1px solid rgba(148,163,184,.1);border-radius:12px;padding:18px 20px;margin-bottom:16px}}
h2{{margin:0;font-size:15px;letter-spacing:.5px}} h2 span{{color:#7a8699;font-weight:400;font-size:12px;margin-left:8px}} .sub{{color:#7a8699;font-size:12px;margin:2px 0 12px}}
.kpis{{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:12px}} .kpis div{{background:rgba(255,255,255,.03);border:1px solid rgba(148,163,184,.08);border-radius:10px;padding:10px 12px}}
.kpis b{{display:block;font:600 19px 'JetBrains Mono',monospace}} .kpis i{{font-style:normal;color:#7a8699;font-size:11px}}
.up{{color:#26d0a5}} .down{{color:#ff5b6b}} .dim{{color:#7a8699}} table{{width:100%;border-collapse:collapse;font-size:12px}}
th,td{{text-align:left;padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.08)}} th{{color:#7a8699;font-weight:500}} table.small{{max-width:520px;margin-bottom:8px}}
.warn{{background:rgba(251,191,36,.08);border:1px solid rgba(251,191,36,.3);color:#fcd34d;border-radius:8px;padding:7px 10px;margin-bottom:10px;font-size:12px}}</style></head>
<body><h1>Paper bots · <b>backtest report</b></h1>
<div class='lead'>Generated {datetime.now().strftime('%b %d %Y %I:%M %p')}. Both bots: risk {cfg['risk_pct']}% per trade including fees {cfg['fee_pct']}% + slippage {cfg['slippage_pct']}% per side.
Project: min reward:risk {P.CONFIG['min_rr']} after costs, trades around the clock, max {P.CONFIG['max_hold_h']}h per trade.
VWAP Reversion: min reward:risk {V.CONFIG['min_rr']} after costs, trades around the clock, max {V.CONFIG['max_hold_h']}h per trade.
Each version tests only the rules its data allows; past results don't guarantee future ones.</div>
{''.join(card(r) for r in results)}
{sweep_html}
<section><h2>Recent trades</h2><table><tr><th>version</th><th>setup</th><th>side</th><th>entry time</th><th>entry</th><th>stop</th><th>target</th><th>exit</th><th>result</th><th>why it triggered</th></tr>{trade_rows}</table></section>
<script>{''.join(eq_js)}</script></body></html>"""


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(f"\n{e.code}")
    except Exception:
        print("\nSomething went wrong. Copy everything below and send it to Claude:\n")
        traceback.print_exc()
    if sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close this window...")
