"""Order books in memory: the hour being recorded is kept as compact number columns instead of one Python dict per
row. Checks it holds EXACTLY the same rows (same values, same column types) as the old list of dicts - so the
heatmap, the levels and the saved hour files are unchanged - and that it takes far less memory and time."""
import _setup  # noqa: F401
import random, sys, tempfile, time, tracemalloc
from pathlib import Path
import numpy as np, pandas as pd
import record_orderbook as rob

R = []
def check(n, c, i=''): R.append(bool(c)); print(('PASS ' if c else 'FAIL ') + n, i)

H = 3_600_000
h0 = 1_797_000_000_000 - 1_797_000_000_000 % H
rng = random.Random(5)
def snapshot(k, levels=77, bucket=25.0):
    mid = 90_000 + rng.uniform(-300, 300)
    rows = [("bid" if i % 2 else "ask", round((mid // bucket - i) * bucket, 8), rng.expovariate(2)) for i in range(levels)]
    return h0 + k * 6000 + rng.randint(0, 999), mid, rows
snaps = [snapshot(k) for k in range(580)]                 # one busy hour of one book (Coinbase BTC: ~580 snapshots)

# the old way, exactly as it was: a list of dicts
old = []
for ts, mid, rows in snaps:
    old += [dict(ts=ts, mid=mid, side=s, price=p, size=z) for s, p, z in rows]
old_df = pd.DataFrame(old)

new = rob.CompactRows()
for ts, mid, rows in snaps:
    new.add(ts, mid, rows)
new_df = new.frame()
check("same number of rows", len(new) == len(old) == 580 * 77, (len(new), len(old)))
check("same columns, in the same order", list(new_df.columns) == list(old_df.columns), list(new_df.columns))
check("same column types", dict(new_df.dtypes.astype(str)) == dict(old_df.dtypes.astype(str)), dict(new_df.dtypes.astype(str)))
check("exactly the same values, row for row (no rounding anywhere)", new_df.equals(old_df))

# the page's heatmap path (current_hour_raw used pd.DataFrame(list(rows), columns=...))
cols = ["ts", "mid", "side", "price", "size"]
check("the heatmap/levels table is identical to before", new_df.equals(pd.DataFrame(list(old), columns=cols)))
check("empty hour: same empty table as before", rob.CompactRows().frame().equals(pd.DataFrame([], columns=cols)))

# saved hour files are byte-for-byte the same data
tmp = Path(tempfile.mkdtemp(prefix="bookmem_"))
st = rob.HourlyStore(tmp / "coinbase_BTC-USD")
for ts, mid, rows in snaps:
    st.add(ts, mid, rows)
st.flush()
saved = pd.read_parquet(st.path_for(st.hour))
ref = pd.DataFrame(old).astype({"ts": "int64", "mid": "float64", "side": "category", "price": "float64", "size": "float32"})
check("the saved hour file holds exactly what the old code saved", saved.equals(ref))

# restart mid-hour: resumes the saved rows, then keeps recording
st2 = rob.HourlyStore(tmp / "coinbase_BTC-USD")
extra = snapshot(590)                                    # later in the same hour
st2.add(*extra)
check("restart mid-hour resumes the saved rows", len(st2.rows) == len(old) + 77, len(st2.rows))
old_resumed = pd.read_parquet(st.path_for(st.hour)).to_dict("records") + [dict(ts=extra[0], mid=extra[1], side=s, price=p, size=z) for s, p, z in extra[2]]
check("...with the same values the old code resumed with", st2.rows.frame().equals(pd.DataFrame(old_resumed).assign(side=lambda d: d["side"].astype(str))))
check("recent() (old charts) gives the same table", st2.recent(1).reset_index(drop=True).equals(
      pd.concat([pd.DataFrame(old_resumed)], ignore_index=True).assign(side=lambda d: d["side"].astype(str))))

# memory: measure both ways for the same hour
tracemalloc.start()
a = []
for ts, mid, rows in snaps:
    a += [dict(ts=ts, mid=mid, side=s, price=p, size=z) for s, p, z in rows]
old_bytes = tracemalloc.get_traced_memory()[0]
tracemalloc.stop(); del a
tracemalloc.start()
b = rob.CompactRows()
for ts, mid, rows in snaps:
    b.add(ts, mid, rows)
new_bytes = tracemalloc.get_traced_memory()[0]
tracemalloc.stop()
check("an hour of one book takes at least 8x less memory", old_bytes >= 8 * new_bytes,
      f"old {old_bytes / 1e6:.1f} MB -> new {new_bytes / 1e6:.2f} MB ({old_bytes / new_bytes:.0f}x smaller)")

# speed: adding a snapshot and building the table (inside the lock) stay quick
t = time.perf_counter()
c = rob.CompactRows()
for ts, mid, rows in snaps:
    c.add(ts, mid, rows)
add_ms = (time.perf_counter() - t) * 1000 / len(snaps)
t = time.perf_counter(); c.frame(); frame_ms = (time.perf_counter() - t) * 1000
t = time.perf_counter(); pd.DataFrame(old_df.to_dict("records")); old_frame_ms = (time.perf_counter() - t) * 1000
check("adding one snapshot takes well under 1 ms", add_ms < 1, f"{add_ms:.3f} ms")
check("building a full hour's table is quick (and faster than from dicts)", frame_ms < 50 and frame_ms < old_frame_ms,
      f"{frame_ms:.1f} ms vs {old_frame_ms:.1f} ms before")

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
