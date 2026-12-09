"""The Learned Filter studies trades Project and its copies closed BEFORE it (or the memory) existed: each one is replayed
plainly (its original plan, on 1m candles or 5m where 1m doesn't reach back), its numbers re-worked from candles that had
closed by then (no look-ahead), never counted twice, and Project still gets nothing."""
import json, tempfile, time; from pathlib import Path; import _setup
import numpy as np, pandas as pd
import trade_memory as M, project as P, fetch_candles as fc
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M1, M5, H = 60_000, 300_000, 3_600_000
cfg = dict(P.CONFIG, max_hold_h=12)

c5 = _setup.practice_candles(days=20)
frames = {tf: fc.resample(c5, ms) for tf, ms in (("15m", 3 * M5), ("1h", 12 * M5), ("4h", 48 * M5))}
full = P.Context(c5, *frames.values(), cfg=cfg)
def ctx_until(i):
    t_end = int(c5["timestamp"].iloc[i]) + M5
    cut = {tf: f[f["timestamp"] + ms <= t_end] for (tf, f), ms in zip(frames.items(), (3 * M5, 12 * M5, 48 * M5))}
    return P.Context(c5.iloc[:i + 1], cut["15m"], cut["1h"], cut["4h"], cfg=cfg)
# 1m candles only for the last 3 days (like the terminal's 1m history): built from the 5m ones, flat inside each 5m
last = c5.iloc[-3 * 288:]
c1 = pd.DataFrame([dict(timestamp=int(r.timestamp) + k * M1, open=r.close, high=r.high, low=r.low, close=r.close, volume=1)
                   for r in last.itertuples() for k in range(5)])
def trade(i, side="long", stop_pct=0.006, rr=1.5, **kw):
    px = float(c5["close"].iloc[i]); s = 1 if side == "long" else -1
    t = dict(coin="BTC", setup="REVERSAL", side=side, signal_time=int(c5["timestamp"].iloc[i]) + M5, entry_time=int(c5["timestamp"].iloc[i]) + M5 + 20_000,
             entry=px, stop=px * (1 - s * stop_pct), target=px * (1 + s * stop_pct * rr), rr=rr, why="target", r=1.0, pnl=1.0,
             reasons={"mode": "RANGE", "origin": "1h swing low"})
    t.update(kw)
    return t
now = int(c5["timestamp"].iloc[-1]) + M5
old_i, new_i = 3000, len(c5) - 400                       # one from before the 1m history, one inside it
tmp = Path(tempfile.mkdtemp()) / "paper" / "lf_account.json"
past = M.PastTrades(tmp, cfg)
t_old = trade(old_i)
t_new = trade(new_i, side="short")
t_mgd = trade(old_i + 50, stop=1.0, orig_stop=float(c5["close"].iloc[old_i + 50]) * 0.994, why="managed exit")
t_mgd["stop"] = float(c5["close"].iloc[old_i + 50])       # Breakeven had moved it to entry
t_feat = trade(old_i + 100, features={"trend": "with", "hour_utc": 3})
t_known = trade(old_i + 150)
known = {("BTC", "REVERSAL", "long", t_known["signal_time"])}
n = past.study([("b3", t_old), ("b5", t_mgd), ("b3", t_new), ("b4", t_feat), ("b3", t_known), ("b4", dict(t_old))], known,
               lambda coin: full, lambda coin: {"1m": c1, "5m": c5}, now)
rows = {r["time"]: r for r in past.rows}
check("studies each past trade once (a copy taking the same setup isn't counted twice; ones already in memory are skipped)",
      n == 4 and len(past.rows) == 4 and t_known["signal_time"] not in rows, (n, len(past.rows)))
r_old = rows[t_old["signal_time"]]
sig = M._Sig(side="long", setup="REVERSAL", time=t_old["signal_time"], entry=t_old["entry"], stop=t_old["stop"], target=t_old["target"],
             rr=1.5, reasons=t_old["reasons"])
check("its numbers are re-worked from the candles that had closed then (NO look-ahead)", r_old["features"] == M.features(ctx_until(old_i), old_i, sig)
      and "rsi5_against" in r_old["features"] and r_old["features"].get("mode") == "range", r_old["features"])
check("older than the 1m history -> replayed on 5m candles; newer -> on 1m", r_old["replayed_on"] == "5m"
      and rows[t_new["signal_time"]]["replayed_on"] == "1m")
sh = dict(coin="BTC", setup="REVERSAL", side="long", time=t_old["signal_time"], start=t_old["entry_time"], entry=t_old["entry"],
          stop=t_old["stop"], target=t_old["target"])
M.follow(sh, c5[c5["timestamp"] >= t_old["entry_time"] - M5 + 1], cfg, now, bar=M5)
check("the outcome is a plain replay of its plan (same as a shadow trade)", r_old["result"] == sh["result"] and r_old["r"] == sh["r"]
      and r_old["result"] in ("target", "stop", "time"), (r_old["result"], sh["result"]))
r_m = rows[t_mgd["signal_time"]]
check("a managed trade is studied on its ORIGINAL stop (what the setup itself was worth)", r_m["stop"] == t_mgd["orig_stop"] and r_m["bot"] == "b5")
check("numbers already saved on a trade are kept as they are", rows[t_feat["signal_time"]]["features"] == {"trend": "with", "hour_utc": 3})
check("labelled as taken + from history (so Patterns leaves it out, the brain uses it)", all(r["skip_kind"] == "taken" and r["source"] == "history" for r in past.rows))
past2 = M.PastTrades(tmp, cfg)
check("kept in its own file and read back after a restart", len(past2.finished()) == 4 and past2.FILE.name == "lf_account_history.jsonl")
check("a second pass adds nothing new", past2.study([("b3", t_old), ("b3", t_new)], set(), lambda c: full, lambda c: {"5m": c5}, now) == 0)
t_far = trade(old_i + 200); t_far["entry_time"] = int(c5["timestamp"].iloc[0]) - 10 * H
past3 = M.PastTrades(tmp.with_name("z_account.json"), cfg)
check("a trade with no candles to replay it isn't learned from (and isn't retried)",
      past3.study([("b3", t_far)], set(), lambda c: None, lambda c: {"1m": c1, "5m": c5}, now) == 0 and past3.finished() == [] and len(past3.rows) == 1)

# ---------- in the terminal ----------
import strategy_vwap as V
T.HERE = Path(tempfile.mkdtemp())
for c in T.C.ORDER:
    T.COIN[c]["candles"].update({"5m": c5, "15m": frames["15m"], "1h": frames["1h"], "4h": frames["4h"], "1m": c1})
    T.COIN[c]["loading"] = None
bots = T.make_bots()
lf = bots["b8"]
check("the Learned Filter reads every Project-family bot's memory (not VWAP's or AMD's) plus its past trades",
      all(bots[k].memory in lf.brain.others for k in ("b3", "b4", "b5", "b6", "b7")) and bots["b2"].memory not in lf.brain.others and bots["b9"].memory not in lf.brain.others
      and lf.past in lf.brain.others)
check("every other brain reads its own past trades too; Project gets none (no brain)",
      all(bots[k].past in bots[k].brain.others for k in ("b2", "b4", "b5", "b6", "b7", "b9")) and bots["b3"].past is None)
bots["b3"].book.closed += [t_old, t_new]
bots["b4"].book.closed += [dict(t_old), t_feat]         # Smart Exits took the same setup as Project, plus another
bots["b5"].book.closed += [t_mgd]
v_trade = dict(trade(old_i + 300), setup="VWAP")
bots["b2"].book.closed += [v_trade]
bots["b8"].book.closed += [trade(old_i + 400)]
n = T.study_past(bots, wait_s=1)
check("each brain studies its OWN bot's past trades", n == {"b2": 1, "b4": 2, "b5": 1, "b6": 0, "b7": 0, "b8": 5, "b9": 0}, n)
fin = lf.brain.finished()
check("the Learned Filter studies Project's, every copy's and its own (each setup once), never VWAP's",
      sum(x.get("source") == "history" for x in fin) == 5 and not any(x["setup"] == "VWAP" for x in fin))
check("Smart Exits' brain has only Smart Exits' trades", sorted(x["time"] for x in bots["b4"].brain.finished())
      == sorted([t_old["signal_time"], t_feat["signal_time"]]))
vw = bots["b2"].brain.finished()
sig = M._Sig(side="long", setup="VWAP", time=v_trade["signal_time"], entry=v_trade["entry"], stop=v_trade["stop"], target=v_trade["target"],
             rr=1.5, reasons=v_trade["reasons"])
check("VWAP's own brain studies VWAP's trades, with numbers from VWAP's candles (no look-ahead)", len(vw) == 1
      and vw[0]["features"] == M.features(V.Context(c5.iloc[:old_i + 301], cfg=V.CONFIG), old_i + 300, sig), vw[0]["features"])
check("each Brain tab diary says what it studied", any("studied 5 past trades from Project and its copies" in d["what"] for d in lf.brain.diary)
      and any("studied 2 past trades from this bot" in d["what"] for d in bots["b4"].brain.diary))
lf.brain.refresh(int(time.time() * 1000))
check("they count as finished memory for its brain", len(lf.brain.rows) >= 5)
check("next start: nothing studied twice", not any(T.study_past(bots, wait_s=1).values()))
check("Project still has no brain (control group)", bots["b3"].brain is None)
src = open(_setup.ROOT / "terminal.py").read()
check("runs in the background on start", "threading.Thread(target=study_past" in src)

# ---------- keeps what it knows through a restart (the Brain tab showed 0 until the next setup came along) ----------
T.HERE = Path(tempfile.mkdtemp())
paper = T.HERE / "data" / "paper"; paper.mkdir(parents=True)
def done_row(k, res):
    return dict(coin="BTC", setup="REVERSAL", side="long", time=T0R + k * H, start=T0R + k * H, entry=100.0, stop=99.0, target=102.0,
                result=res, r=1.68 if res == "target" else -1.0, exit_time=T0R + k * H + H, skip_kind="taken", features={"trend": "with"})
T0R = int(time.time() * 1000) - 400 * H
(paper / "project_learned_filter_account_shadows.jsonl").write_text("".join(json.dumps(done_row(k, "stop" if k % 3 else "target")) + "\n" for k in range(20)))
(paper / "project_account_shadows.jsonl").write_text("".join(json.dumps(done_row(k + 100, "target")) + "\n" for k in range(15)))
(paper / "project_learned_filter_account_history.jsonl").write_text("".join(json.dumps(dict(done_row(k + 200, "stop"), source="history")) + "\n" for k in range(10)))
b2 = T.make_bots()
lf2 = b2["b8"]
check("before: right after a start nothing is loaded into the brain yet (the old bug)", lf2.brain.summary()["memory"] == 0)
lf2.brain.keep_fresh(int(time.time() * 1000))
check("after a restart its memory is read back from disk straight away: own + Project's + past trades", lf2.brain.summary()["memory"] == 45,
      lf2.brain.summary()["memory"])
check("...and only re-read every 30s (cheap)", lf2.brain.keep_fresh(int(time.time() * 1000)) is False)
lf2.brain.stats["skipped"] = 7
lf2.brain._last_ref = 0; lf2.brain.keep_fresh(int(time.time() * 1000))
b3_ = T.make_bots()
check("its counters (setups skipped) survive a restart too", b3_["b8"].brain.stats["skipped"] == 7)
check("the bot loop keeps it fresh", "self.brain.keep_fresh(now)" in src)
print(f"\n{sum(R)}/{len(R)} passed")
