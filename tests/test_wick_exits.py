"""Stops and targets trigger when a candle wicks through them, not only when the sampled live price lands past them.
Before: exits only looked at the order books' mid every ~2 seconds, so a quick spike through the stop or target was missed."""
import tempfile; from pathlib import Path; import _setup
import numpy as np, pandas as pd
import terminal as T, strategy_vwap as S
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M = 60_000
T.HERE = Path(tempfile.mkdtemp())                  # never the real data folder
T0 = 1_796_000_000_000 // M * M
def bot():
    b = T.PaperBot("bw", "Test", S, S.CONFIG, ("VWAP",), "wick_account.json", needs_futures=False)
    b.book.closed, b.book.open = [], []
    return b
def pos(side="long", entry=100.0, stop=99.0, target=102.0, t=T0 + 10_000, **kw):
    p = dict(coin="BTC", setup="VWAP", side=side, entry_time=t, entry=entry, stop=stop, target=target, qty=1.0, fees=0.1,
             risk_usd=1.2, reasons={}, signal_time=t)
    p.update(kw); return p
def candles(rows):                                  # [(minute index, high, low)] -> 1m frame (close in the middle)
    return pd.DataFrame([dict(timestamp=T0 + i * M, open=100.0, high=h, low=l, close=(h + l) / 2, volume=1.0) for i, h, l in rows])
def run(b, rows, now):
    T.COIN["BTC"]["candles"] = {"1m": candles(rows)}
    b.wick_exits(now)
def opened(b, p):                                   # a trade the bot just opened: the next check (2s later) sees it
    b.book.open = [p]
    run(b, [(0, 100.2, 99.8)], int(p["entry_time"]) + 2_000)

b = bot(); opened(b, pos())
run(b, [(0, 98.0, 97.0), (1, 100.5, 99.5), (2, 100.4, 98.9), (3, 100.2, 99.8)], T0 + 4 * M + 5_000)
check("long: a wick below the stop closes the trade at the stop", len(b.book.closed) == 1 and b.book.closed[0]["why"] == "stop"
      and b.book.closed[0]["exit_time"] == T0 + 3 * M and b.book.closed[0].get("wick"), b.book.closed[:1] and b.book.closed[0]["exit_time"])
b = bot(); opened(b, pos())
run(b, [(0, 98.0, 97.0), (1, 100.5, 99.5)], T0 + 2 * M + 5_000)
check("the entry minute's earlier dip below the stop is ignored", b.book.open and not b.book.closed)
b = bot(); opened(b, pos())
run(b, [(1, 102.3, 99.6)], T0 + 2 * M + 1)
check("long: a wick above the target closes at the target", b.book.closed and b.book.closed[0]["why"] == "target")
b = bot(); opened(b, pos(side="short", entry=100.0, stop=101.0, target=98.0))
run(b, [(1, 101.2, 99.9)], T0 + 2 * M + 1)
check("short: a wick above the stop closes at the stop", b.book.closed and b.book.closed[0]["why"] == "stop")
b = bot(); opened(b, pos())
run(b, [(1, 102.5, 98.5)], T0 + 2 * M + 1)
check("both touched in one candle: the stop counts (cautious)", b.book.closed and b.book.closed[0]["why"] == "stop")
b = bot(); opened(b, pos())
run(b, [(1, 100.5, 99.5), (2, 100.6, 98.95)], T0 + 2 * M + 20_000)
check("the candle still forming counts too (closes at 'now')", b.book.closed and b.book.closed[0]["exit_time"] == T0 + 2 * M + 20_000)
b = bot(); p = pos(); opened(b, p)
run(b, [(1, 100.8, 99.4), (2, 100.9, 100.3)], T0 + 3 * M + 1)           # fine so far
p["stop"] = 100.0                                                         # moved to breakeven during minute 3
run(b, [(1, 100.8, 99.4), (2, 100.9, 100.3), (3, 100.95, 99.9)], T0 + 3 * M + 30_000)
check("after a stop move, old candles aren't re-checked against the new stop (and not the minute it moved in)", b.book.open and not b.book.closed)
run(b, [(1, 100.8, 99.4), (2, 100.9, 100.3), (3, 100.95, 99.9), (4, 100.5, 99.95)], T0 + 5 * M + 1)
check("...later candles are checked against the moved stop", b.book.closed and b.book.closed[0]["exit"] < 100.0 + 0.2, b.book.closed and b.book.closed[0]["exit"])
b = bot(); b.book.open = [pos(mgmt=[dict(t=T0, what="moved")], stop=99.9)]
run(b, [(1, 100.5, 99.5), (2, 100.4, 99.95)], T0 + 3 * M + 1)
check("a trade whose stop was moved before this update isn't closed on old candles", b.book.open and not b.book.closed)
b = bot(); opened(b, pos())
run(b, [(1, 100.5, 99.5), (2, 100.4, 99.6)], T0 + 3 * M + 1)
check("no wick through: stays open", b.book.open and not b.book.closed)
b = bot(); b.book.open = [pos()]                   # already open before this update (no check had seen it yet)
run(b, [(1, 100.5, 98.0), (2, 100.4, 99.6), (3, 100.3, 99.7)], T0 + 3 * M + 30_000)
check("a trade already open before this update isn't closed on its old candles", b.book.open and not b.book.closed)
run(b, [(1, 100.5, 98.0), (2, 100.4, 99.6), (3, 100.3, 99.7), (4, 100.2, 98.9)], T0 + 5 * M + 1)
check("...but from then on a wick through its stop closes it", b.book.closed and b.book.closed[0]["why"] == "stop")
src = Path(T.__file__).read_text(encoding="utf-8")
check("the live loop runs the wick check every step", "self.wick_exits(now, hold)" in src)
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
