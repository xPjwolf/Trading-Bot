"""Reliability: saves that used to fail or lose data. Each check failed on the code before the fix. Everything runs in
a temporary folder, never your real data.

  accounts     the paper-account save retries while Windows has the file open (backup / antivirus); a PC that stopped
               mid-save can't mix leftover archive lines into the trade list; a damaged account file is never
               overwritten by a fresh $10,000 account (kept in data/damaged, or the last save's copy is used)
  memory       a shadow trade / decision finished just before the PC stopped isn't counted twice; the open lists'
               saves retry while the file is busy; the brain's diary save retries instead of silently skipping
  order books  a damaged 5m summary or hour file no longer breaks the heatmap / levels on every refresh
  small files  coins.json, the data-check report, OpenIndex state files and the weekly review save via retrying swaps
  power cuts   every safe save is flushed to the disk before it's swapped in
"""
import json, tempfile, time, threading
from pathlib import Path
import _setup
import numpy as np, pandas as pd
import terminal as T, strategy_vwap as S, trade_memory as M, trade_brain as TB, record_orderbook as rob, safe_io

R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

T.HERE = Path(tempfile.mkdtemp(prefix="reliab_"))      # never the real data folder
def bot():
    return T.PaperBot("br", "Test", S, S.CONFIG, ("VWAP",), "rel_account.json", needs_futures=False)
def trade(i):
    return dict(coin="BTC", setup="VWAP", side="long", entry_time=1_796_000_000_000 + i * 60_000, exit_time=1_796_000_000_000 + i * 60_000 + 1,
                entry=100.0, exit=101.0, stop=99.0, target=102.0, qty=1.0, pnl=1.0, r=1.0, why="target", id=i)

class Busy:
    """Path.replace refusing the first `n` times, like Windows while another program has the file open."""
    def __init__(self, n=2, match=None):
        self.n, self.calls, self.match, self.real = n, 0, match, Path.replace
    def __enter__(self):
        me = self
        def fake(p, target):
            if me.match is None or me.match in str(target):
                me.calls += 1
                if me.calls <= me.n:
                    raise PermissionError("file in use")
            return me.real(p, target)
        Path.replace = fake
        return self
    def __exit__(self, *a):
        Path.replace = self.real

# ---------- accounts ----------
b = bot(); b.book.closed = [trade(0)]
try:
    with Busy(2, "rel_account.json") as bz:
        b.save()
    ok = json.loads(b.FILE.read_text())["closed"][0]["id"] == 0
except Exception as e:
    ok = repr(e)
check("account save waits while Windows has the file open, then saves", ok is True, ok)

b = bot(); b.KEEP = 3
b.book.closed = [trade(i) for i in range(5)]           # 2 go to the archive
b.save()
check("setup: 2 oldest trades archived", b.archived == 2 and len(b.ARCHIVE.read_text().splitlines()) == 2)
# the PC stopped while the archive was being added to (one line written, the next cut short) - before the account
# file was saved
with open(b.ARCHIVE, "a", encoding="utf-8") as f:
    f.write(json.dumps(trade(2)) + "\n" + '{"coin": "BTC", "setu')
b2 = bot(); b2.KEEP = 3
check("restart after that: the account still loads with its 5 trades", [x["id"] for x in b2.book.closed] == [0, 1, 2, 3, 4],
      [x["id"] for x in b2.book.closed])
b2.book.closed += [trade(5), trade(6)]                 # two more trades close -> more archiving
b2.save()
b3 = bot(); b3.KEEP = 3
ids = [x["id"] for x in b3.book.closed]
check("leftover archive lines are trimmed before adding more: every trade once, in order", ids == list(range(7)), ids)

b4 = bot()
b4.FILE.write_text('{"equity": 10500, "start": 10000, "open": [], "clo')   # damaged account file
tmpcopy = b4.FILE.with_suffix(".tmp")
if tmpcopy.exists():
    tmpcopy.unlink()
b5 = bot()
kept = list((T.HERE / "data" / "damaged").rglob("rel_account*.json"))
check("damaged account file is kept in data/damaged, not overwritten by a fresh account", len(kept) == 1
      and "clo" in kept[0].read_text(), kept)
good = dict(equity=12345.0, start=10000.0, open=[], closed=[trade(9)], archived=0)
b5.FILE.write_text('{"equity": 1')                     # damaged again, but the last save's temporary copy is complete
b5.FILE.with_suffix(".tmp").write_text(json.dumps(good))
b6 = bot()
check("...and if the last save's finished copy is there, the account is recovered from it", b6.book.equity == 12345.0
      and [x["id"] for x in b6.book.closed] == [9], b6.book.equity)

# ---------- memory ----------
acct = T.HERE / "data" / "paper" / "mem_account.json"
sm = M.SetupMemory(acct, S.CONFIG)
sh = dict(coin="BTC", setup="VWAP", side="long", time=1_796_000_000_000, start=1_796_000_000_000, entry=100.0, stop=99.0,
          target=102.0, skip="x", skip_kind="full", features={}, rules_ver=None)
fin = dict(sh, r=2.0, exit_t=1_796_000_600_000, why="target")
sm.DONE.write_text(json.dumps(fin) + "\n")             # finished and written down...
sm.OPEN.write_text(json.dumps([sh]))                   # ...but the PC stopped before the open list was saved
sm2 = M.SetupMemory(acct, S.CONFIG)
check("a shadow trade finished just before the PC stopped isn't followed (and counted) twice", sm2.open == [] and len(sm2.done) == 1,
      (len(sm2.open), len(sm2.done)))
with Busy(2, "shadows_open") as bz:
    try:
        sm2.open = [dict(sh, time=1_796_000_900_000)]; sm2.save_open(); ok = True
    except Exception as e:
        ok = repr(e)
check("shadow list save waits while the file is busy", ok is True and json.loads(sm2.OPEN.read_text())[0]["time"] == 1_796_000_900_000, ok)

dl = M.DecisionLog(acct, S.CONFIG)
rec = dict(bot="b4", trade="1-VWAP-long", t=5, action="move", kind="stop_to_be", value=None)
dl.DONE.write_text(json.dumps(dict(rec, value=0.4, done_t=9)) + "\n")
dl.OPEN.write_text(json.dumps([rec, dict(rec, t=6)]))
dl2 = M.DecisionLog(acct, S.CONFIG)
check("a decision finished just before the PC stopped isn't counted twice (the unfinished one stays)",
      [x["t"] for x in dl2.open] == [6] and len(dl2.done) == 1, [x["t"] for x in dl2.open])
with Busy(2, "decisions_open"):
    try:
        dl2.save_open(); ok = True
    except Exception as e:
        ok = repr(e)
check("decision list save waits while the file is busy", ok is True, ok)

bp = T.HERE / "data" / "paper" / "rel_brain.json"
br = TB.Brain(sm2, S.CONFIG, path=bp)
with Busy(2, "rel_brain.json"):
    br.note(1_796_000_000_000, "studied 3 past trades")
saved = json.loads(bp.read_text()) if bp.exists() else {}
check("brain diary save waits while the file is busy (it used to skip the save silently)",
      any(d.get("what") == "studied 3 past trades" for d in saved.get("diary", [])), saved)

# ---------- order books ----------
H = 3_600_000
now = int(time.time() * 1000)
h_prev = now - now % H - H
store = rob.HourlyStore(T.HERE / "data" / "orderbook" / "coinbase_REL-USD")
good_hour = store.path_for(rob.HourlyStore.hour_of(h_prev))
pd.DataFrame({"ts": [h_prev + 1000, h_prev + 400_000], "mid": [100.0, 100.5], "side": ["bid", "ask"], "price": [99.0, 101.0],
              "size": [1.0, 2.0]}).astype({"side": "category", "size": "float32"}).to_parquet(good_hour, index=False)
bad_hour = store.path_for(rob.HourlyStore.hour_of(h_prev - H))
bad_hour.write_bytes(b"PAR1 cut short")
T.ensure_rollups(store)
check("a damaged hour file is set aside instead of failing every summary", not bad_hour.exists()
      and list((T.HERE / "data" / "damaged").rglob(bad_hour.stem + ".*")))
roll = T.rollup_dir(store) / good_hour.name
check("the good hour is summarized, with no temporary files left", roll.exists() and not list(T.rollup_dir(store).glob("*.tmp")))
roll.write_bytes(b"PAR1 half")                          # a summary damaged by a crash
try:
    fine = T.rollups_since(store, h_prev - 2 * H); ok = True
except Exception as e:
    ok = repr(e)
check("a damaged 5m summary no longer breaks the heatmap's longer ranges", ok is True, ok)
T.rollups_since(store, h_prev - 2 * H)
check("...and it gets rebuilt from the hour's file", roll.exists() and len(pd.read_parquet(roll)) > 0)
bad2 = store.path_for(rob.HourlyStore.hour_of(h_prev - 2 * H)); bad2.write_bytes(b"PAR1 x")
try:
    raw = T.recent_raw(store, h_prev - 3 * H, 3); ok = len(raw) == 2
except Exception as e:
    ok = repr(e)
check("a damaged hour file no longer breaks the 2h heatmap / levels", ok is True, ok)

# ---------- small files go through the retrying swap ----------
import coins, data_check, openindex_checkup, sync_openindex, weekly_review, open_interest
src = {m.__name__: Path(m.__file__).read_text() for m in (coins, data_check, openindex_checkup, sync_openindex, weekly_review, open_interest)}
plain = {k: v.count("tmp.replace(") for k, v in src.items() if v.count("tmp.replace(")}
check("no small file is saved with a plain swap any more (all retry while busy)", not plain, plain)
check("the OpenIndex page id is saved via a temp file (losing it would cost a new page)",
      "STATE.write_text(" not in src["sync_openindex"])
check("futures market list is saved via a temp file", "META_FILE.write_text(" not in src["open_interest"])

# ---------- power cuts: the finished file is flushed to the disk before it's swapped in ----------
import os
synced, real_fsync = [], os.fsync
os.fsync = lambda fd: synced.append(fd) or real_fsync(fd)
try:
    t1 = T.HERE / "x.tmp"; t1.write_text("hello")
    safe_io.atomic_replace(t1, T.HERE / "x.json")
finally:
    os.fsync = real_fsync
check("every safe save is flushed to the disk before the swap (survives a sudden power cut)", synced and (T.HERE / "x.json").read_text() == "hello")
t0 = time.perf_counter()
for k in range(50):
    t1 = T.HERE / "y.tmp"; t1.write_text("x" * 1000); safe_io.atomic_replace(t1, T.HERE / "y.json")
check("...and it stays quick (50 saves)", time.perf_counter() - t0 < 5, f"{time.perf_counter() - t0:.2f}s")

print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
