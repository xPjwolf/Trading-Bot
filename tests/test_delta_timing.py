"""Futures delta timing: Coinalyze also sends the 5-minute bar that is still forming. The bots must judge a candle
only on a bar that had closed before we pulled it (open_interest.settled_until), never on the forming one."""
import tempfile, time
from pathlib import Path
import _setup
import open_interest as oi
import coins as C
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

oi.HERE = Path(tempfile.mkdtemp())                 # never the real data folder
T0 = 1_797_000_000 - 1_797_000_000 % 300          # seconds, on a 5-minute boundary
coin = "ETH"
check("test coin has no 1-minute futures data", not C.COINS[coin]["futures_1m"])

def pull(at, bars):
    """One Coinalyze pull made at time `at`: bars = {bar_start_s: (volume, buy_volume)}, forming bar included."""
    real_time, real_call = oi.time.time, oi.call
    oi.time.time = lambda: at
    oi.call = lambda path, key, n_calls=1, **p: [dict(symbol="M1", history=[dict(t=t, v=v, bv=bv) for t, (v, bv) in bars.items()])]
    try:
        oi.fetch("k", ["M1"], "volume", "5min", coin)
    finally:
        oi.time.time, oi.call = real_time, real_call

class Bot:                                         # just what delta_5m needs
    M5 = 300_000
delta = lambda t_s: T.PaperBot.delta_5m(Bot(), coin, t_s * 1000)

prev, cur = T0 - 300, T0                           # `cur` is the candle T0..T0+300 the bot will judge
# pull 40s after `prev` closed: Coinalyze returns `prev` (finished) and `cur` with only 40s of trades
pull(T0 + 40, {prev: (100.0, 60.0), cur: (5.0, 1.0)})
old_way = next((2 * r[2] - r[1] for r in oi.volume_series("5m", coin) if r[0] == cur * 1000), None)
check("(proof) the forming bar sits in the data, and the old lookup would have used it", old_way == -3.0, old_way)
check("forming bar is NOT used as this candle's delta", delta(cur) is None, delta(cur))
check("the finished bar before it is used", delta(prev) == 20.0, delta(prev))
# 1 second after `cur` closes the bot looks again: still only the 40s version -> keeps waiting
check("right after the close: still waiting for a pull made after the close", delta(cur) is None)
# the next pull, 40s after `cur` closed, brings the finished bar (and the next forming one)
pull(T0 + 340, {prev: (100.0, 60.0), cur: (80.0, 20.0), cur + 300: (3.0, 2.0)})
check("after a pull made after the close: the finished delta is used", delta(cur) == -40.0, delta(cur))
check("...and the next forming bar is not", delta(cur + 300) is None)
# a pull made only a few seconds after the close is too early to trust
pull(T0 + 300 + 300 + oi.SETTLE_S - 5, {cur + 300: (9.0, 4.0)})
check(f"a pull less than {oi.SETTLE_S}s after the close doesn't count yet", delta(cur + 300) is None)
check("terminal start (nothing pulled yet): no delta from old saved files", oi.settled_until("volume", "5min", "SOL") == 0)
print(f"\n{sum(R)}/{len(R)} passed")
