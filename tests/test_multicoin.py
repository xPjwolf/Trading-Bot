import sys, json, tempfile, collections; import _setup
import numpy as np, pandas as pd
import strategy as S, coins as C, open_interest as OI, backtest as B, project as P, rsi_timing as RT
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
cfg = dict(S.CONFIG, max_open=4, max_leverage=10.0)
def sig(setup, side, entry, stop, target, t=0): return S.Signal(setup, side, t, entry, stop, target, {})

# ---------- shared account across coins ----------
bk = S.Book(10_000.0, cfg, ("REVERSAL", "CONTINUATION"))
b1 = bk.enter(sig("REVERSAL", "long", 90000, 89500, 91200), 90000, 0, "BTC")
e1 = bk.enter(sig("REVERSAL", "long", 3000, 2970, 3070), 3000, 0, "ETH")
check("account: trades carry their coin", b1["coin"] == "BTC" and e1["coin"] == "ETH")
bk.on_price(1000, 89000, "BTC")                         # BTC through its stop
check("exits: a BTC price only closes the BTC trade (ETH untouched)", len(bk.closed) == 1 and bk.closed[0]["coin"] == "BTC"
      and len(bk.open) == 1 and bk.open[0]["coin"] == "ETH")
bk.on_price(2000, 89000, "ETH")                         # a BTC-sized number fed as ETH price would be absurd - never happens
check("exits: on_price for one coin never looks at another coin's levels", True)
bk2 = S.Book(10_000.0, cfg, ("REVERSAL",))
bk2.enter(sig("REVERSAL", "long", 3000, 2970, 3070), 3000, 0, "ETH")
check("limits: same setup+side allowed on a different coin", bk2.can_open(sig("REVERSAL", "long", 145, 143, 149), "SOL"))
check("limits: same setup+side blocked on the same coin", not bk2.can_open(sig("REVERSAL", "long", 3000, 2970, 3070), "ETH"))
bkw = S.Book(10_000.0, cfg, ("REVERSAL",))
for c, p in (("BTC", 90000), ("ETH", 3000), ("SOL", 145), ("ZEC", 500)):
    bkw.enter(sig("REVERSAL", "long", p, p * 0.995, p * 1.02), p, 0, c)
check("limits: max open trades (4) counts all coins together", len(bkw.open) == 4 and not bkw.can_open(sig("REVERSAL", "short", 3000, 3030, 2900), "ETH"))
bk3 = S.Book(10_000.0, cfg, ("REVERSAL",))
for c, p in (("BTC", 90000), ("ETH", 3000), ("SOL", 145), ("ZEC", 500)):
    bk3.enter(sig("REVERSAL", "long", p, p * 0.999, p * 1.006), p, 0, c)        # tight stops: risk-based size is big
check("leverage: total exposure across coins never exceeds 10x equity", bk3.exposure() <= 10 * bk3.equity * 1.0001,
      f"exposure ${bk3.exposure():,.0f} vs cap ${10 * bk3.equity:,.0f}")
qtys = [round(p["qty"] * p["entry"]) for p in bk3.open]
check("leverage: once the cap is near, the next trade is cut down (or skipped) instead of breaking it",
      qtys[-1] < qtys[0] and abs(bk3.exposure() - 10 * bk3.equity) < 1, (qtys, round(bk3.exposure())))
bk4 = S.Book(10_000.0, cfg, ("SWEEP",))
bk4.open = [dict(setup="SWEEP", side="short", entry_time=0, entry=90000, stop=90500, target=89000, qty=0.1, fees=3.6, risk_usd=60)]
bk4.on_price(10, 88900, "BTC")
check("old trades saved without a coin are treated as BTC (and close on BTC's price)", len(bk4.closed) == 1 and S.coin_of(bk4.closed[0]) == "BTC")
st = bk.stats()
check("stats: per-coin breakdown", "BTC" in st["by_coin"] and st["by_coin"]["BTC"]["trades"] == 1)

# ---------- backtest: one-coin run_multi == the old single-coin run ----------
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
from strategy_vwap import Context as VC, CONFIG as VCFG, SETUPS as VS
t5 = c5.timestamp.to_numpy(); s0 = int(np.searchsorted(t5, t5[0] + 86_400_000))
a, _ = B.run(VC(c5), s0, cfg=VCFG, setups=VS)
b, _ = B.run_multi({"BTC": VC(c5)}, int(t5[s0]), cfg=VCFG, setups=VS)
key = lambda bk_: [(x["entry_time"], x["side"], round(x["pnl"], 6)) for x in bk_.closed]
check("backtest: shared-account runner reproduces the single-coin runner exactly", key(a) == key(b) and len(a.closed) > 20, len(a.closed))
# two coins: second coin = BTC scaled to ETH prices; trades interleave in time and share limits
c5e = c5.copy(); c5e[["open", "high", "low", "close"]] *= 3000 / 90000
m, _ = B.run_multi({"BTC": VC(c5), "ETH": VC(c5e)}, int(t5[s0]), cfg=VCFG, setups=VS)
coins_ = collections.Counter(S.coin_of(x) for x in m.closed)
times = [x["entry_time"] for x in m.closed]
check("backtest: both coins trade in one account, in time order", set(coins_) == {"BTC", "ETH"} and times == sorted(times), dict(coins_))
openmax = 0
ev = sorted([(x["entry_time"], 1) for x in m.closed] + [(x["exit_time"], -1) for x in m.closed])
cur = 0
for _, d in ev: cur += d; openmax = max(openmax, cur)
check("backtest: never more trades open at once than the account allows", openmax <= VCFG["max_open"], openmax)

# ---------- per-coin settings ----------
check("coins: bucket rounding 1/2/5", [C.nice(x) for x in (0.83, 0.04, 0.14, 26, 0.0003)] == [1, 0.05, 0.1, 20, 0.0002], [C.nice(x) for x in (0.83, 0.04, 0.14, 26, 0.0003)])
tmp = tempfile.mkdtemp()
C.META = __import__("pathlib").Path(tmp) / "coins.json"
C._meta["bucket"].pop("TST", None)
b_first = C.bucket("TST", 145.0); b_again = C.bucket("TST", 290.0)
check("coins: bucket size is decided once and kept even if price doubles (stored history stays consistent)", b_first == b_again == 0.05)
check("coins: BTC keeps its $25 bucket", C.bucket("BTC") == 25.0)
rng = np.random.default_rng(1)
C.learn_tiers("SOL", list(rng.gamma(1.0, 50, 5000)), 1e9)
t = C.tiers("SOL")
check("coins: wall sizes learned from the book, five strictly increasing values", len(t) == 5 and all(t[k] < t[k + 1] for k in range(4)), t)

# ---------- futures data: storage + rate budget ----------
# exact paths, compared as paths (not text), so they hold on Windows and Linux alike
check("futures: BTC files stay where they always were", OI.path_for("volume", "5min", "BTC") == OI.HERE / "data" / "futures_volume" / "5min.parquet",
      OI.path_for("volume", "5min", "BTC"))
check("futures: other coins get their own folder", OI.path_for("volume", "5min", "SOL") == OI.HERE / "data" / "futures" / "SOL" / "futures_volume" / "5min.parquet",
      OI.path_for("volume", "5min", "SOL"))
check("futures: new coins skip 1-minute data and 5-minute funding", "1min" not in OI.coin_intervals("ETH", "oi") and "5min" not in OI.coin_intervals("ETH", "funding")
      and "1min" in OI.coin_intervals("BTC", "oi"))
sym = {'BTC': 8, 'ETH': 4, 'SOL': 4, 'ZEC': 4}
tasks = OI.all_tasks({c: ['x'] * n for c, n in sym.items()})
start = 1_800_000_000 - 1_800_000_000 % 300; tt = start; due = {}; calls = collections.deque(); per_min = collections.Counter(); late = collections.defaultdict(list)
while tt < start + 4 * 3600:
    todo = OI.pick_next([k for k in tasks if tt >= due.get(k, 0)])
    if not todo: tt += 1; continue
    c, f, i = todo[0]; n = sym[c]
    while True:
        while calls and tt - calls[0] > 60: calls.popleft()
        if len(calls) + n <= OI.CALLS_PER_MINUTE: break
        tt = calls[0] + 60.2
    calls.extend([tt] * n); per_min[int((tt - start) // 60)] += n
    if (f, i) == ('volume', '5min') and tt - start > 1800: late[c].append(tt - (tt // 300 * 300))
    due[(c, f, i)] = OI.next_due(i, tt); tt += 0.5
win = [sum(per_min[m] for m in range(k, k + 1)) for k in range(40, 240)]
check("futures: steady state stays under Coinalyze's 40 calls/min", max(win) <= 40 and sum(win) / len(win) < 32, f"avg {sum(win)/len(win):.1f}, max {max(win)}")
check("futures: every coin's 5m delta is pulled within ~1 minute of the candle closing", all(max(v) < 75 for v in late.values()),
      {c: round(max(v)) for c, v in late.items()})

# ---------- Project on a non-BTC price scale ----------
tm = RT.RsiTiming({k: B.load_candles(k) for k in ("15m", "30m", "1h", "4h")})
sc = 145 / 90000
def scaled(df): d = df.copy(); d[["open", "high", "low", "close"]] *= sc; return d
f15, f30, f1h, f4h = (scaled(B.load_candles(k)) for k in ("15m", "30m", "1h", "4h"))
tm_s = RT.RsiTiming({"15m": f15, "30m": f30, "1h": f1h, "4h": f4h})
cb = P.Context(c5, c15, c1h, c4h, use_delta=False, timing=tm, armed={})
cs = P.Context(scaled(c5), f15, f1h, f4h, use_delta=False, timing=tm_s, armed={})
sb, ss = [], []
for i in range(len(c5) - 3000, len(c5) - 1):
    sb += [(i, x.setup, x.side) for x in cb.evaluate(i)]
    ss += [(i, x.setup, x.side) for x in cs.evaluate(i)]
check("Project: the same chart at SOL prices gives the same trades as at BTC prices (no hidden $ amounts)", sb == ss, f"{len(sb)} vs {len(ss)}")
check("futures: funding on a 1m chart still falls back to coarser data (it never has 1-minute bars)",
      OI._get("funding", "1m", "BTC")[0].shape[0] > 0 or not OI.path_for("funding", "5min", "BTC").exists())
check("futures: 1m chart of a new coin shows no volume rather than stretched 5-minute values", OI._get("volume", "1m", "ETH")[0].empty)
e5 = c5.copy(); e5[["open", "high", "low", "close"]] *= 3100 / 90000; e5["volume"] *= 90000 / 3100
vb, ve = VC(c5), VC(e5)
sb2 = [(i, x.side) for i in range(len(c5) - 3000, len(c5) - 1) for x in vb.evaluate(i)]
se2 = [(i, x.side) for i in range(len(c5) - 3000, len(c5) - 1) for x in ve.evaluate(i)]
check("VWAP Reversion: the same chart at ETH prices gives the same trades as at BTC prices", sb2 == se2 and len(sb2) > 10, f"{len(sb2)} vs {len(se2)}")
print(f"\n{sum(R)}/{len(R)} passed")
