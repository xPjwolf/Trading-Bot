import sys; import _setup
import fetch_candles as fc
M = 60_000
class Ex:
    id = 'fake'; timeframes = {'1m': 60}
    def __init__(s, now, listed, gaps): s.now, s.listed, s.gaps, s.calls = now, listed, gaps, 0
    def parse_timeframe(s, tf): return 60
    def milliseconds(s): return s.now
    def fetch_ohlcv(s, sym, tf, since=None, limit=1000):
        s.calls += 1
        end = since + 300 * M
        out = []
        t = (since + M - 1) // M * M
        while t < min(end, s.now):
            if t >= s.listed and not any(a <= t < b for a, b in s.gaps):
                out.append([t, 1, 2, 0.5, 1.5, 10])
            t += M
        return out
now = 10_000 * M
ok = True
def check(name, cond, info=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, info)
# listed after the requested start, plus a 12-hour outage
ex = Ex(now, listed=3_000 * M, gaps=[(5_000 * M, 5_720 * M)])
rows = fc.fetch_history(ex, 'X', '1m', 0, quiet=True)
ts = [r[0] for r in rows]
check('reaches the present despite pre-listing and outage', ts and ts[-1] == now - M, ts[-1] if ts else None)
check('keeps candles after the outage', any(t >= 5_720 * M for t in ts))
check('no duplicates / in order', ts == sorted(set(ts)))
check('expected candle count', len(ts) == (now - 3_000 * M) // M - 720, len(ts))
check('request count stays small', ex.calls < 50, ex.calls)
# a normal coin: one window at a time, stops at the present
ex3 = Ex(now, listed=0, gaps=[])
r3 = fc.fetch_history(ex3, 'X', '1m', now - 900 * M, quiet=True)
check('normal coin: all 900 candles, 3 requests', len(r3) == 900 and ex3.calls == 3, (len(r3), ex3.calls))
# nothing new yet at the live edge: one request, no loop
ex4 = Ex(now, listed=0, gaps=[])
r4 = fc.fetch_history(ex4, 'X', '1m', now - 30_000, quiet=True)
check('live edge: one request', ex4.calls == 1 and r4 == [], ex4.calls)
print('ALL OK' if ok else 'FAILURES')
