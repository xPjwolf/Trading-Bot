"""
trade_memory.py - the bots' memory of every setup they found, so you can see which conditions win.

WHAT IT RECORDS
  1. A SNAPSHOT of each setup's numbers at the moment the bot judged it (RSI, futures delta, trend, the move before,
     volume, volatility, session...). Every number comes from candles that had already closed - nothing from later.
     Taken trades carry their snapshot on the trade itself (trade["features"]).
  2. SHADOW TRADES: setups a bot found but did NOT take (account full, cooldown, already in one, a copy's extra rule
     turned it down...). Each one is followed on 1-minute candles exactly as if it had been taken - same entry,
     stop, target and time limit - to see what WOULD have happened. If a candle touches both the stop and the target,
     it counts as a loss (the cautious choice). Results are in R after fees and slippage, like real trades.

  3. Taken setups are followed the same plain way too (skip_kind "taken"), so the brain (trade_brain.py) learns
     from one consistent outcome for every setup. The Patterns tab uses the real result for taken trades instead.

WHAT IT NEVER DOES
  It doesn't change any trade by itself; it only watches and writes things down. Each bot's brain (trade_brain.py)
  reads it. Project has no brain, so Project (the control group) trades exactly as before.

FILES (per bot, next to its account file in data/paper/)
  <account>_shadows.jsonl        finished shadow trades, one per line, never trimmed (reading it back is capped)
  <account>_shadows_open.json    shadow trades still being followed
"""

import json
from safe_io import atomic_replace   # swaps a finished temp file in, retrying while Windows has it open
import math
import re
import time
from datetime import datetime, timezone

import numpy as np

H = 3_600_000
M1, M5 = 60_000, 300_000
READ_CAP = 20_000                     # finished shadow trades read back at start (newest)
OPEN_CAP = 400                        # shadow trades followed at once (oldest dropped beyond this)


# ---------------- the snapshot ----------------

def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _session(hour):
    return "Asia" if hour < 7 else "London" if hour < 13 else "New York" if hour < 21 else "Late US"


def _level_type(origin):
    s = (origin or "").lower()
    if not s:
        return None
    if s.startswith("correction"):
        return "correction (continuation)"
    if "imbalance" in s or "fair value gap" in s:
        return "imbalance / gap zone"
    for tf in ("4h", "1h", "15m"):
        if tf in s:
            return f"{tf} swing level" if "swing" in s else f"{tf} level"
    return "session / day high-low"


_RSI_RE = re.compile(r"RSI\s+(\d+(?:\.\d+)?)->(\d+(?:\.\d+)?):\s+([\d.]+)\s+pts/candle\s+[<>]=?\s+needed\s+([\d.]+)")


def features(ctx, i, sig, delta=None):
    """Numbers describing setup `sig` at 5m candle i of `ctx`. Side-relative where it matters (+ = in the trade's
    favour), so longs and shorts share one meaning. Any number that can't be worked out is simply left out."""
    s = 1 if sig.side == "long" else -1
    t = int(sig.time)
    f = {}
    dt = datetime.fromtimestamp(t / 1000, tz=timezone.utc)
    f["hour_utc"] = dt.hour
    f["weekend"] = dt.weekday() >= 5
    f["rr"] = _num(getattr(sig, "rr", None))
    reasons = getattr(sig, "reasons", None) or {}
    try:
        c, atr = ctx.c, ctx.atr
        price = float(c[i])
        a5 = float(atr[i]) if atr[i] > 0 else None
        a1h = None
        if hasattr(ctx, "atr1h_at"):
            a1h = _num(ctx.atr1h_at(int(ctx.t5[i])))
        if not a1h and a5:
            a1h = a5 * math.sqrt(12)                     # rough 1h ATR from the 5m one
        if a1h:
            f["stop_atr1h"] = abs(float(sig.entry) - float(sig.stop)) / a1h
            if i >= 12:
                f["move_1h_atr1h"] = s * (price - float(c[i - 12])) / a1h
        if a5 and i >= 60:
            base = float(np.median(atr[max(0, i - 288):i]))
            if base > 0:
                f["volatility"] = a5 / base
        rng = float(ctx.h[i] - ctx.l[i])
        if rng > 0:
            f["candle_body"] = s * float(c[i] - ctx.o[i]) / rng   # +1 = full candle in the trade's direction
        r5 = _num(ctx.rsi[i])
        if r5 is not None:
            f["rsi5_against"] = r5 if s > 0 else 100 - r5        # low = stretched against the trade (oversold for a long)
    except Exception:
        pass
    try:
        vol = ctx.c5["volume"].to_numpy(dtype=float)
        if i >= 20:
            avg = float(vol[i - 20:i].mean())
            if avg > 0:
                f["volume_ratio"] = float(vol[i]) / avg
    except Exception:
        pass
    try:
        d = delta if delta is not None else (getattr(ctx, "delta", None) or {}).get(int(ctx.t5[i]))
        if d is not None:
            past = [abs(v) for k, v in (getattr(ctx, "delta", None) or {}).items()
                    if int(ctx.t5[i]) - 48 * M5 <= k < int(ctx.t5[i]) and v is not None]
            typ = float(np.median(past)) if len(past) >= 12 else None
            if typ:
                f["delta_strength"] = s * float(d) / typ        # + = futures flow agreeing, in "typical candles"
    except Exception:
        pass
    try:
        if hasattr(ctx, "trend"):
            tr = int(ctx.trend(int(ctx.t5[i])))
            f["trend"] = "with" if tr == s else "against" if tr == -s else "unclear"
    except Exception:
        pass
    try:
        fr = ctx.funding_at(t) if hasattr(ctx, "funding_at") else None
        if fr is not None:
            f["funding_side"] = s * float(fr)                    # + = traders on the trade's side are paying
    except Exception:
        pass
    m = _RSI_RE.search(str(reasons.get("15m_rsi", "")))
    if m:
        ext, now, speed, need = (float(x) for x in m.groups())
        f["rsi15_extreme"] = ext if s < 0 else 100 - ext         # high = was very stretched before turning
        if need > 0:
            f["rsi15_margin"] = speed / need                     # 1.0 = turned exactly as fast as learned
    if reasons.get("mode"):
        f["mode"] = "range" if str(reasons["mode"]).upper() == "RANGE" else "trending"
    lt = _level_type(reasons.get("origin"))
    if lt:
        f["level"] = lt
    w = re.match(r"(\d+)\s*min", str(reasons.get("waited", "")))
    if w:
        f["waited_min"] = int(w.group(1))
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in f.items() if v is not None}


# ---------------- shadow trades ----------------

def _cost(price, cfg):
    return price * (2 * cfg["fee_pct"] + 2 * cfg["slippage_pct"]) / 100


def r_at(sh, exit_price, cfg):
    """R after fees and slippage for a shadow trade closed at exit_price (same maths as the account's trades)."""
    s = 1 if sh["side"] == "long" else -1
    cost = _cost(sh["entry"], cfg)
    risk = abs(sh["entry"] - sh["stop"]) + cost
    return (s * (exit_price - sh["entry"]) - cost) / risk if risk > 0 else 0.0


def follow(sh, c1, cfg, now, bar=None):
    """Move one shadow trade forward on 1m candles (DataFrame or None). Returns True once it has finished.
    Sets sh['result'] ('target' / 'stop' / 'time'), sh['r'], sh['exit_time'], sh['exit'] and best/worst points.
    bar: candle length in ms (default 1 minute; past trades older than the 1m history are replayed on 5m)."""
    M1 = bar or globals()["M1"]
    if c1 is None or not len(c1):
        return False
    start = int(sh.get("checked_to") or sh.get("start") or sh["time"])
    ts = c1["timestamp"].to_numpy(dtype=np.int64)
    a = int(np.searchsorted(ts, start, side="left"))
    end_t = int(sh.get("end") or (int(sh.get("start") or sh["time"]) + int(cfg["max_hold_h"] * H)))
    s = 1 if sh["side"] == "long" else -1
    hi, lo, cl = (c1[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    for j in range(a, len(ts)):
        tj = int(ts[j])
        if tj + M1 > now:                                 # only finished 1m candles
            break
        fav, adv = (hi[j], lo[j]) if s > 0 else (lo[j], hi[j])
        sh["best"] = round(max(sh.get("best", 0.0), float(s * (fav - sh["entry"]))), 8)    # price distance, not R
        sh["worst"] = round(max(sh.get("worst", 0.0), float(s * (sh["entry"] - adv))), 8)
        hit_stop = (lo[j] <= sh["stop"]) if s > 0 else (hi[j] >= sh["stop"])
        hit_tgt = (hi[j] >= sh["target"]) if s > 0 else (lo[j] <= sh["target"])
        if hit_stop or hit_tgt:                           # both in one candle -> count it as the stop (cautious)
            res, px = ("stop", sh["stop"]) if hit_stop else ("target", sh["target"])
            sh.update(result=res, exit=float(px), exit_time=tj + M1, r=round(float(r_at(sh, px, cfg)), 4))
            return True
        if tj + M1 >= end_t:
            sh.update(result="time", exit=float(cl[j]), exit_time=tj + M1, r=round(float(r_at(sh, cl[j], cfg)), 4))
            return True
        sh["checked_to"] = tj + M1
    if now - end_t > 6 * H and int(sh.get("checked_to") or 0) < end_t:   # candles for its window never arrived
        sh.update(result="no data", r=None, exit_time=now)
        return True
    return False


class SetupMemory:
    """One bot's shadow trades. Thread safety: the bot calls everything while holding its own lock."""

    def __init__(self, account_file, cfg):
        self.cfg = cfg
        self.DONE = account_file.with_name(account_file.stem + "_shadows.jsonl")
        self.OPEN = account_file.with_name(account_file.stem + "_shadows_open.json")
        self.open, self.done = [], []
        self._last_follow = 0.0
        try:
            self.open = json.loads(self.OPEN.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"  couldn't read {self.OPEN.name} ({e}) - starting fresh")
        try:
            lines = self.DONE.read_text(encoding="utf-8").splitlines()[-READ_CAP:]
            for ln in lines:
                try:
                    self.done.append(json.loads(ln))
                except ValueError:
                    pass                                  # a half-written last line after a crash
        except FileNotFoundError:
            pass
        # the PC stopped between writing a finished shadow trade and saving the open list: it's in both files, and
        # following it again would count its outcome twice in the bots' memory. Keep the finished copy only.
        done_keys = {self.key(x) for x in self.done}
        self.open = [x for x in self.open if self.key(x) not in done_keys]
        self._seen = {self.key(x) for x in self.open + self.done[-2000:]}

    @staticmethod
    def key(x):
        return (x.get("coin", "BTC"), x["setup"], x["side"], int(x["time"]))

    def add(self, coin, sig, why, kind, feats, rules_ver=None, price=None, now=None):
        """Start following a setup that wasn't taken, entered like a real trade would have been: at the live price
        when the bot judged it (else the candle's close), from that moment on. Returns True if it's new."""
        entry = float(price or sig.entry)
        sh = dict(coin=coin, setup=sig.setup, side=sig.side, time=int(sig.time), start=int(now or sig.time),
                  entry=entry, stop=float(sig.stop), target=float(sig.target), skip=why, skip_kind=kind,
                  features=feats or {}, rules_ver=rules_ver)
        long_ = sig.side == "long"
        if not ((sh["stop"] < entry < sh["target"]) if long_ else (sh["target"] < entry < sh["stop"])):
            return False                                  # price was already past the stop or target: couldn't be traded
        sh["rr"] = round(r_at(sh, sh["target"], self.cfg), 3)
        k = self.key(sh)
        if k in self._seen:
            return False
        self._seen.add(k)
        self.open.append(sh)
        del self.open[:-OPEN_CAP]
        self.save_open()
        return True

    def relabel(self, coin, setup, side, t, kind):
        """Change how a followed setup is labelled (e.g. a waiting entry that filled becomes "taken")."""
        k = (coin, setup, side, int(t))
        for x in self.open:
            if self.key(x) == k:
                x["skip_kind"] = kind
                self.save_open()
                return True
        return False

    def step(self, candles_1m, now, every_s=20):
        """Follow every open shadow trade. candles_1m: coin -> 1m DataFrame (or a function returning that).
        Cheap: runs at most every `every_s` seconds, and not at all while nothing is being followed."""
        if not self.open or time.time() - self._last_follow < every_s:
            return 0
        self._last_follow = time.time()
        if callable(candles_1m):
            candles_1m = candles_1m()
        finished = []
        for sh in self.open:
            try:
                if follow(sh, candles_1m.get(sh.get("coin", "BTC")), self.cfg, now):
                    finished.append(sh)
            except Exception as e:
                sh.update(result="no data", r=None, exit_time=now, error=f"{type(e).__name__}: {e}")
                finished.append(sh)
        if finished:
            ids = {id(x) for x in finished}
            self.open = [x for x in self.open if id(x) not in ids]
            for x in finished:
                x.pop("checked_to", None)
            self.DONE.parent.mkdir(parents=True, exist_ok=True)
            with open(self.DONE, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(x) + "\n" for x in finished))
            self.done += finished
            del self.done[:-READ_CAP]
            self.version = getattr(self, "version", 0) + 1     # tells the brains something new has finished
        self.save_open()
        return len(finished)

    def save_open(self):
        self.OPEN.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.OPEN.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.open), encoding="utf-8")
        atomic_replace(tmp, self.OPEN)

    def reset(self):
        """Account reset: keep the old shadow history aside rather than deleting it."""
        stamp = int(time.time())
        for p in (self.DONE, self.OPEN):
            if p.exists():
                p.replace(p.with_name(f"{p.stem}_reset_{stamp}{p.suffix}"))
        self.open, self.done, self._seen = [], [], set()
        self.version = getattr(self, "version", 0) + 1

    def finished(self):
        return [x for x in self.done if x.get("r") is not None]


# =====================================================================================================================
# PAST TRADES - trades the Project family closed before the memory existed (or before the Learned Filter did), turned
# into the same kind of memory rows so the Learned Filter can study them from day one. Each one is replayed exactly like
# a shadow trade: the ORIGINAL plan (entry, first stop, first target, time limit) on 1-minute candles, or on 5-minute
# candles where the 1-minute history doesn't reach back that far (stop wins if one candle touches both: cautious).
# The setup's numbers are re-worked from the candles that had closed at that moment (no look-ahead). Quiet; one file:
#   <account>_history.jsonl
# =====================================================================================================================

class _Sig:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _bars_from(df, t0):
    if df is None or not len(df):
        return None
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    return df.iloc[int(np.searchsorted(ts, t0, side="left")):] if ts[0] <= t0 else None


class PastTrades:
    def __init__(self, account_file, cfg):
        self.cfg = cfg
        self.FILE = account_file.with_name(account_file.stem + "_history.jsonl")
        self.rows = []
        try:
            for ln in self.FILE.read_text(encoding="utf-8").splitlines():
                try:
                    self.rows.append(json.loads(ln))
                except ValueError:
                    pass
        except FileNotFoundError:
            pass
        self._keys = {SetupMemory.key(x) for x in self.rows}
        self.studied_at = None

    def finished(self):
        return [x for x in self.rows if x.get("r") is not None]

    def study(self, trades, known, ctx_for, candles_for, now):
        """trades: [(bot key, closed trade)], oldest bots' plans first (Project first, so its plan wins a tie).
        known: memory keys already learned from (never counted twice). ctx_for(coin) -> Context over the whole
        history (or None); candles_for(coin) -> {"1m": df, "5m": df}. Returns how many new trades it studied."""
        new = []
        for bot, t in trades:
            try:
                coin = t.get("coin", "BTC")
                sig_t = int(t.get("signal_time") or t["entry_time"])
                k = (coin, t["setup"], t["side"], sig_t)
                if k in known or k in self._keys:
                    continue
                self._keys.add(k)
                stop, target = float(t.get("orig_stop", t["stop"])), float(t.get("orig_target", t["target"]))
                row = dict(coin=coin, setup=t["setup"], side=t["side"], time=sig_t, start=int(t["entry_time"]),
                           entry=float(t["entry"]), stop=stop, target=target, skip="studied from a past trade",
                           skip_kind="taken", source="history", bot=bot, rules_ver=t.get("rules_ver"))
                long_ = t["side"] == "long"
                if not ((stop < row["entry"] < target) if long_ else (target < row["entry"] < stop)):
                    continue
                row["rr"] = round(r_at(row, target, self.cfg), 3)
                feats = t.get("features")
                if not feats or "error" in feats:
                    feats, ctx = {}, ctx_for(coin)
                    if ctx is not None:
                        idx = np.where(ctx.t5 == sig_t - M5)[0]
                        if len(idx):
                            sig = _Sig(side=t["side"], setup=t["setup"], time=sig_t, entry=row["entry"], stop=stop,
                                       target=target, rr=t.get("rr") or row["rr"], reasons=t.get("reasons") or {})
                            feats = features(ctx, int(idx[0]), sig)
                row["features"] = feats
                cs = candles_for(coin) or {}
                for tf, bar in (("1m", M1), ("5m", M5)):
                    c = _bars_from(cs.get(tf), row["start"])
                    if c is not None and follow(row, c, self.cfg, now, bar=bar) and row.get("r") is not None:
                        row["replayed_on"] = tf
                        break
                    for f in ("result", "r", "exit", "exit_time", "best", "worst", "checked_to"):
                        row.pop(f, None)
                if row.get("r") is None:
                    row.update(result="no data", r=None)
                row.pop("checked_to", None)
                new.append(row)
            except Exception as e:                        # one odd old trade must never stop the rest
                print(f"  couldn't study a past trade ({type(e).__name__}: {e})")
        if new:
            self.FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(self.FILE, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(x) + "\n" for x in new))
            self.rows += new
            self.version = getattr(self, "version", 0) + 1
        self.studied_at = int(now)
        return sum(1 for x in new if x.get("r") is not None)


# =====================================================================================================================
# DECISION LOG - every decision made DURING a trade (a stop or target moved, an early exit, or a close "hold" call),
# by any bot that can make one (Smart Exits, Breakeven, the brains). Each record keeps the trade's state, the market's
# numbers at that candle, what was done, and - once known - what it was worth compared with not acting: both paths are
# followed on 1-minute candles. Quiet: nothing is printed; files live in data/paper/ (never on GitHub).
#   <account>_decisions.jsonl         finished decisions (both paths known)
#   <account>_decisions_open.json     decisions still being followed
# =====================================================================================================================
SNAP_VER = 1                          # bump if the snapshot's fields change, so old and new records never mix
HOLD_MARKS = (0.5, 1.0, -0.5)         # "hold" checks: when an open trade first reaches these R (at most 3 per trade)


def decision_kind(action, side, entry, risk, old_stop, new_stop, old_target, new_target, note=""):
    """Plain category of a decision: exit / hold / stop_to_be / stop_lock / stop_tighten / target_closer / target_further.
    A stop the rule itself calls "breakeven" (it may sit a little past entry to cover fees) counts as stop_to_be."""
    if action in ("exit", "hold"):
        return action
    s = 1 if side == "long" else -1
    if risk > 0 and new_stop is not None and abs(new_stop - old_stop) > 1e-12:
        ns = s * (new_stop - entry) / risk
        if abs(ns) <= 0.1 or ("breakeven" in str(note).lower() and abs(ns) <= 0.5):
            return "stop_to_be"
        return "stop_lock" if ns > 0.1 else "stop_tighten"
    if new_target is not None and old_target is not None and abs(new_target - old_target) > 1e-12:
        return "target_closer" if s * (new_target - old_target) < 0 else "target_further"
    return "other"


class DecisionLog:
    def __init__(self, account_file, cfg):
        self.cfg = cfg
        self.DONE = account_file.with_name(account_file.stem + "_decisions.jsonl")
        self.OPEN = account_file.with_name(account_file.stem + "_decisions_open.json")
        self.open, self.done = [], []
        self._last_follow = 0.0
        try:
            self.open = json.loads(self.OPEN.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            pass
        try:
            for ln in self.DONE.read_text(encoding="utf-8").splitlines()[-READ_CAP:]:
                try:
                    self.done.append(json.loads(ln))
                except ValueError:
                    pass
        except FileNotFoundError:
            pass
        done_keys = {self.dkey(x) for x in self.done}      # finished but still listed as open (PC stopped between saves)
        self.open = [x for x in self.open if self.dkey(x) not in done_keys]

    @staticmethod
    def dkey(x):
        return (x.get("bot"), x.get("trade"), x.get("t"), x.get("action"), x.get("kind"))

    def record(self, bot, pos, rule, action, price, now, feats=None, old_stop=None, old_target=None, note=""):
        """Write down one decision. action: 'exit' (closed early at price), 'move' (stop/target changed from
        old_* to the trade's current levels) or 'hold' (checked, kept the plan)."""
        s = 1 if pos["side"] == "long" else -1
        entry = float(pos["entry"])
        orig = float(pos.get("orig_stop", pos["stop"] if old_stop is None else old_stop))
        risk = abs(entry - orig)
        if risk <= 0 or not price:
            return None
        o_stop = float(pos["stop"] if old_stop is None else old_stop)
        o_tgt = float(pos["target"] if old_target is None else old_target)
        n_stop, n_tgt = float(pos["stop"]), float(pos["target"])
        end = int(pos["entry_time"]) + int(self.cfg["max_hold_h"] * H)
        lv = lambda st, tg: dict(coin=pos.get("coin", "BTC"), side=pos["side"], setup=pos["setup"], time=int(now), start=int(now),
                                 end=end, entry=entry, stop=st, target=tg)
        if action == "exit":
            did, alt = dict(fixed=float(price)), lv(o_stop, o_tgt)
        elif action == "move":
            did, alt = lv(n_stop, n_tgt), lv(o_stop, o_tgt)
        else:                                             # hold: kept the plan vs closing right now
            did, alt = lv(n_stop, n_tgt), dict(fixed=float(price))
        rec = dict(ver=SNAP_VER, bot=bot, trade=f"{int(pos['entry_time'])}-{pos['setup']}-{pos['side']}", coin=pos.get("coin", "BTC"),
                   side=pos["side"], setup=pos["setup"], t=int(now), rule=rule, action=action,
                   kind=decision_kind(action, pos["side"], entry, risk, o_stop, n_stop if action == "move" else None, o_tgt,
                                      n_tgt if action == "move" else None, note),
                   entry=entry, risk=risk, price=float(price), r_now=round(s * (price - entry) / risk, 4),
                   mins_in=int((now - int(pos["entry_time"])) // M1), to_stop_r=round(s * (price - o_stop) / risk, 4),
                   to_target_r=round(s * (o_tgt - price) / risk, 4), old_stop=o_stop, old_target=o_tgt,
                   new_stop=n_stop if action == "move" else None, new_target=n_tgt if action == "move" else None,
                   new_stop_r=round(s * (n_stop - entry) / risk, 4) if action == "move" else None,
                   new_target_r=round(s * (n_tgt - entry) / risk, 4) if action == "move" else None,
                   features=feats or {}, note=note, did=did, alt=alt)
        self.open.append(rec)
        del self.open[:-OPEN_CAP]
        self.save_open()
        return rec

    def _r(self, rec, path):
        s = 1 if rec["side"] == "long" else -1
        px = path.get("fixed", path.get("exit"))
        return None if px is None else s * (px - rec["entry"]) / rec["risk"]

    def step(self, candles_1m, now, every_s=20):
        """Follow both paths of every open decision; once both are known, store its value (R did - R alternative)."""
        if not self.open or time.time() - self._last_follow < every_s:
            return 0
        self._last_follow = time.time()
        if callable(candles_1m):
            candles_1m = candles_1m()
        finished = []
        for rec in self.open:
            try:
                for k in ("did", "alt"):
                    p = rec[k]
                    if "fixed" in p or p.get("result"):
                        continue
                    follow(p, candles_1m.get(rec["coin"]), self.cfg, now)
                if all("fixed" in rec[k] or rec[k].get("result") for k in ("did", "alt")):
                    bad = any(rec[k].get("result") == "no data" for k in ("did", "alt"))
                    rd, ra = self._r(rec, rec["did"]), self._r(rec, rec["alt"])
                    rec.update(value=None if bad or rd is None or ra is None else round(rd - ra, 4),
                               r_did=rd, r_alt=ra, done_t=now)
                    finished.append(rec)
            except Exception as e:
                rec.update(value=None, error=f"{type(e).__name__}: {e}", done_t=now)
                finished.append(rec)
        if finished:
            ids = {id(x) for x in finished}
            self.open = [x for x in self.open if id(x) not in ids]
            self.DONE.parent.mkdir(parents=True, exist_ok=True)
            with open(self.DONE, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(x) + "\n" for x in finished))
            self.done += finished
            del self.done[:-READ_CAP]
            self.version = getattr(self, "version", 0) + 1     # tells the brains something new has finished
        self.save_open()
        return len(finished)

    def save_open(self):
        self.OPEN.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.OPEN.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.open), encoding="utf-8")
        atomic_replace(tmp, self.OPEN)

    def reset(self):
        stamp = int(time.time())
        for p in (self.DONE, self.OPEN):
            if p.exists():
                p.replace(p.with_name(f"{p.stem}_reset_{stamp}{p.suffix}"))
        self.open, self.done = [], []

    def finished(self):
        return [x for x in self.done if x.get("value") is not None and x.get("ver") == SNAP_VER]
