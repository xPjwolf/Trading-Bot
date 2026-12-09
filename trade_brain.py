"""
trade_brain.py - a "brain" for each bot except Project: it looks up the bot's memory (trade_memory.py) before an
entry and while a trade is open.

WHAT IT LEARNS FROM
  Every setup the bot found and how it played out, taken or not: the plain outcome with the setup's own entry, stop,
  target and time limit (target / stop / time limit, in R after costs). Only outcomes that had FINISHED before the
  moment of the decision are used, so it never peeks at the future. Project has no brain: it's the control group.

FILTERING OUT LUCK
  - A win that came within 30% of its stop before reaching the target counts as half a win ("lucky win").
    A loss that got 70% of the way to its target before reversing counts as half a loss ("unlucky loss").
  - A rule from memory only counts when it's clearly beyond luck: at least 30 similar trades, a strict 99% range,
    and (for the condition groups on the Patterns tab) the same result in the older and the newer half of the data.
  - Until the bot has 60 finished outcomes, the brain only watches and takes every setup (it says "learning").

ENTRY - before taking a setup, it finds the 50 most similar past setups (same coin, setup, direction, trend... and
  the closest numbers: RSI, delta, the move before, volume, volatility, stop distance) and estimates how often they
  reached the target, the stop or the time limit. It SKIPS the setup only when memory clearly says it loses:
    - the similar setups' average result is below break-even even at the top of its 99% range, or
    - the setup falls into more proven-losing groups than proven-winning ones AND the similar setups lose on average.
  Otherwise it takes it, exactly as the bot's rules say.

EXIT - on each 5m close it looks at an open trade's profit so far. Among the similar past setups that had got at
  least that far, if most still ended at the stop (clearly beyond luck: the 99% range sits above 50%), it banks the
  profit now instead of waiting.

ESTIMATE - each trade it takes carries the estimate it made at entry (chance of target / stop / time limit), shown in
  the trade's review on the dashboard.
"""

import json
import math
import warnings

import numpy as np

import journal

MIN_MEMORY = 60          # finished outcomes before the brain acts (it only watches until then)
K = 50                   # similar past setups looked at
MIN_SIMILAR = 30         # similar setups needed before a rule counts
Z = 2.58                 # 99%
LUCKY = 0.7              # a win whose worst point came within 30% of the stop (or a loss that got 70% to target)
EXIT_MIN_R = 0.5         # the exit check starts once a trade is at least +0.5R before costs
NUMERIC = ("rsi5_against", "delta_strength", "move_1h_atr1h", "stop_atr1h", "volume_ratio", "volatility",
           "candle_body", "rsi15_margin", "rsi15_extreme", "rr")
CATEGORIC = (("coin", 1.0), ("setup", 1.0), ("side", 0.5), ("trend", 1.0), ("level", 0.5), ("mode", 0.5), ("session", 0.5))


def session(hour):
    return None if hour is None else "Asia" if hour < 7 else "London" if hour < 13 else "New York" if hour < 21 else "Late US"


def wilson(k, n, z=Z):
    """Likely range for a share k/n (k may be fractional - luck-weighted counts)."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(max(0.0, p * (1 - p) / n + z * z / (4 * n * n))) / d
    return (max(0.0, c - h), min(1.0, c + h))


def luck_weight(x):
    """1 for a clean outcome, 0.5 for a lucky win or an unlucky loss (judged from how close it came to the other end)."""
    risk = abs(x["entry"] - x["stop"])
    reward = abs(x["target"] - x["entry"])
    if risk <= 0:
        return 1.0
    if x.get("result") == "target" and x.get("worst", 0.0) >= LUCKY * risk:
        return 0.5
    if x.get("result") == "stop" and reward > 0 and x.get("best", 0.0) >= LUCKY * reward:
        return 0.5
    return 1.0


class Brain:
    """One bot's brain. Rebuilt from its memory whenever new outcomes have finished (cheap: only then)."""

    def __init__(self, memory, cfg, path=None):
        self.memory, self.cfg, self.path = memory, cfg, path
        self.others = []                                  # extra memories read too (e.g. its own past trades), deduped
        self._sig = None
        self.rows, self.X, self.cats = [], None, []
        self.report = None
        self.stats = dict(skipped=0, exits=0, judged=0, flips=0, kept=0)
        self.diary, self.beliefs = [], {}                 # what it learned / stopped believing, and since when
        if path is not None:
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                self.diary, self.beliefs = d.get("diary", []), d.get("beliefs", {})
            except (FileNotFoundError, ValueError):
                pass

    # ---------- the memory, as numbers ----------
    def _finished_cached(self):
        """finished(), worked out again only when one of the memories it reads has changed (it's called before
        every entry and exit check; going through tens of thousands of past setups each time added up)."""
        key = _mems_key([self.memory] + self.others)
        hit = getattr(self, "_fin_cache", None)
        if key is not None and hit is not None and hit[0] == key:
            return hit[1]
        fin = self.finished()
        cand = [x for x in fin if x.get("result") in ("target", "stop", "time")]
        cand.sort(key=lambda x: int(x["time"]))
        latest = max((int(x.get("exit_time") or 0) for x in cand), default=0)
        out = (fin, cand, latest)
        if key is not None:
            self._fin_cache = (key, out)
        return out

    def finished(self):
        """Its own memory first, then the others; a setup seen in more than one counts once."""
        seen, out = set(), []
        for m in [self.memory] + self.others:
            for x in m.finished():
                k = (x.get("coin", "BTC"), x["setup"], x["side"], int(x["time"]))
                if k not in seen:
                    seen.add(k)
                    out.append(x)
        return out

    def refresh(self, now):
        fin, cand, latest = self._finished_cached()
        if latest <= now:                                 # the usual case: every finished outcome is in the past
            done = cand
        else:
            done = [x for x in fin if x.get("result") in ("target", "stop", "time") and int(x.get("exit_time") or 0) <= now]
            done.sort(key=lambda x: int(x["time"]))
        sig = (len(done), done[-1].get("exit_time") if done else 0)
        if sig == self._sig:
            return
        self._sig = sig
        self.rows = done
        # each past setup's numbers are worked out once and remembered (keyed by the setup itself), so a rebuild
        # after one new outcome only has to do the new one - the same numbers as working them all out again
        old, cache = getattr(self, "_rowc", {}), {}
        books = self.__dict__.setdefault("_code_books", {k: {} for k, _ in CATEGORIC})
        per = []
        for x in done:
            hit = old.get(id(x))
            if hit is None or hit[0] is not x:
                fi = x.get("features") or {}
                cat = self._cat_of(x, fi)
                risk = abs(x["entry"] - x["stop"])
                hit = (x, dict(f=fi, xrow=[_num(fi.get(k)) for k in NUMERIC], cat=cat,
                               code=tuple(books[k].setdefault(cat.get(k), len(books[k])) for k, _ in CATEGORIC),
                               w=luck_weight(x), r=float(x["r"]), res=x["result"], risk=risk, best=float(x.get("best", 0.0)),
                               worst=float(x.get("worst", 0.0)), rr=abs(x["target"] - x["entry"]), cost=_cost(x["entry"], self.cfg),
                               t=int(x["time"]),
                               prow=dict(f=fi, r=float(x["r"]), t=int(x["time"]), shadow=x.get("skip_kind") != "taken",
                                         coin=x.get("coin", "BTC"), setup=x["setup"], side=x["side"])))
            cache[id(x)] = hit
            per.append(hit[1])
        self._rowc = cache
        X = np.array([p["xrow"] for p in per], dtype=float).reshape(len(done), len(NUMERIC))
        with warnings.catch_warnings():                   # a number no setup has yet -> neutral
            warnings.simplefilter("ignore", RuntimeWarning)
            self.mu = np.nanmean(X, axis=0) if len(done) else np.zeros(len(NUMERIC))
            sd = np.nanstd(X, axis=0) if len(done) else np.ones(len(NUMERIC))
        self.sd = np.where((sd > 0) & np.isfinite(sd), sd, 1.0)
        self.mu = np.where(np.isfinite(self.mu), self.mu, 0.0)
        self.X = (X - self.mu) / self.sd
        self.cats = [p["cat"] for p in per]
        codes = np.array([p["code"] for p in per], dtype=np.int64).reshape(len(done), len(CATEGORIC))
        self._cat_codes = {k: (codes[:, j], books[k]) for j, (k, _) in enumerate(CATEGORIC)}
        self.w = np.array([p["w"] for p in per], dtype=float)
        self.r = np.array([p["r"] for p in per], dtype=float)
        self.res = np.array([p["res"] for p in per])
        self.risk = np.array([p["risk"] for p in per], dtype=float)
        safe = np.where(self.risk > 0, self.risk, 1.0)
        self.best_r = np.array([p["best"] for p in per], dtype=float) / safe
        rows = [p["prow"] for p in per]
        rows.sort(key=lambda z: z["t"])
        self.report = journal.pattern_report(rows)
        self._update_diary(now)
        self.t = np.array([p["t"] for p in per], dtype=np.int64)
        self.worst_r = np.array([p["worst"] for p in per], dtype=float) / safe
        self.rr0 = np.array([p["rr"] for p in per], dtype=float) / safe
        self.cost_r = np.array([p["cost"] for p in per], dtype=float) / safe
        self.on_refresh()

    def on_refresh(self):
        pass

    def _update_diary(self, now):
        """Note each proven pattern the day it was first proven, and when one stops holding up."""
        if len(self.rows) < MIN_MEMORY or not self.report:
            return
        cur = {}
        for kind, word in (("take", "wins"), ("avoid", "loses")):
            for g in self.report[kind]:
                cur[f"{g['feature']}: {g['group']} {word}"] = g
        changed = False
        for k, g in cur.items():
            if k not in self.beliefs:
                self.beliefs[k] = int(now)
                self.diary.append(dict(t=int(now), what=f"learned: {k} ({g['n']} setups, {g['avg_r']:+.2f}R average)"))
                changed = True
        for k in [k for k in self.beliefs if k not in cur]:
            del self.beliefs[k]
            self.diary.append(dict(t=int(now), what=f"stopped believing: {k} (no longer clear of luck)"))
            changed = True
        if len(self.rows) >= MIN_MEMORY and not any("started acting" in x["what"] for x in self.diary):
            self.diary.append(dict(t=int(now), what=f"started acting: {len(self.rows)} finished setups in memory"))
            changed = True
        del self.diary[:-200]
        if changed:
            self._save_diary()

    def note(self, now, what):
        """Add one line to the diary (e.g. past trades it studied)."""
        self.diary.append(dict(t=int(now), what=what))
        del self.diary[:-200]
        self._save_diary()

    def _save_diary(self):
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(diary=self.diary, beliefs=self.beliefs)), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                pass

    def growth(self, points=120):
        """Memory size over time (taken vs skipped setups whose outcome is known), for the Brain tab's chart."""
        hit = getattr(self, "_growth", None)              # only changes when the memory does
        if hit is not None and hit[0] == (self._sig, points, len(self.rows)):
            return [list(p) for p in hit[1]]
        out = self._growth_calc(points)
        self._growth = ((self._sig, points, len(self.rows)), out)
        return [list(p) for p in out]

    def _growth_calc(self, points):
        rows = sorted(self.rows, key=lambda x: int(x.get("exit_time") or 0))
        if not rows:
            return []
        step = max(1, len(rows) // points)
        out, real = [], 0
        for n, x in enumerate(rows, 1):
            real += x.get("skip_kind") == "taken"
            if n % step == 0 or n == len(rows):
                out.append([int(x.get("exit_time") or 0), real, n - real])
        return out

    @staticmethod
    def _cat_of(x, f):
        return dict(coin=x.get("coin", "BTC"), setup=x.get("setup"), side=x.get("side"), trend=f.get("trend"),
                    level=f.get("level"), mode=f.get("mode"), session=session(f.get("hour_utc")))

    def similar(self, coin, sig_setup, side, feats, k=K):
        """Indexes of the k most similar past setups (closest numbers + matching kind of setup)."""
        n = len(self.rows)
        if not n:
            return np.array([], dtype=int)
        q = (np.array([_num(feats.get(c)) for c in NUMERIC], dtype=float) - self.mu) / self.sd
        diff = self.X - q
        both = np.isfinite(diff)
        d2 = np.where(both, diff * diff, 0.0).sum(axis=1)
        cnt = both.sum(axis=1)
        d = np.sqrt(d2 / np.maximum(cnt, 1)) + np.where(cnt == 0, 3.0, 0.0)
        mine = self._cat_of(dict(coin=coin, setup=sig_setup, side=side), feats)
        codes = getattr(self, "_cat_codes", None)
        for key, wt in CATEGORIC:
            v = mine.get(key)
            if v is None:
                continue
            if codes is not None and len(codes[key][0]) == n:     # same answer as comparing one by one, in one step
                arr, ids = codes[key]
                d = d + wt * (arr != ids.get(v, -1)).astype(float)
            else:
                d = d + wt * np.array([c.get(key) != v for c in self.cats], dtype=float)
        return np.argsort(d, kind="stable")[:min(k, n)]

    # ---------- entry ----------
    def estimate(self, coin, setup, side, feats, now):
        """Chance of target / stop / time limit from the most similar past setups, luck-weighted."""
        self.refresh(now)
        n = len(self.rows)
        if n < MIN_MEMORY:
            return dict(state="learning", memory=n, need=MIN_MEMORY,
                        text=f"still learning ({n} of {MIN_MEMORY} finished setups in memory) - no estimate yet")
        idx = self.similar(coin, setup, side, feats)
        w, res, r = self.w[idx], self.res[idx], self.r[idx]
        W = float(w.sum())
        p = {k: float(w[res == k].sum()) / W for k in ("target", "stop", "time")}
        rng = {k: wilson(p[k] * W, W) for k in p}
        avg = float((w * r).sum() / W)
        var = float((w * (r - avg) ** 2).sum() / W) * len(idx) / max(1, len(idx) - 1)
        half = Z * math.sqrt(var / W) if W > 1 else float("inf")
        lucky = int((w < 1).sum())
        return dict(state="ready", memory=n, similar=len(idx), weight=round(W, 1), lucky=lucky,
                    p_target=p["target"], p_stop=p["stop"], p_time=p["time"],
                    target_range=rng["target"], stop_range=rng["stop"], avg_r=avg, avg_lo=avg - half, avg_hi=avg + half,
                    text=(f"From the {len(idx)} most similar past setups ({lucky} lucky/unlucky ones counted as half): "
                          f"{p['target']:.0%} reached the target, {p['stop']:.0%} the stop, {p['time']:.0%} the time limit. "
                          f"Average {avg:+.2f}R (likely {avg - half:+.2f}R to {avg + half:+.2f}R)."))

    def groups_for(self, coin, setup, side, feats):
        """The proven winning / losing condition groups (Patterns tab rules) this setup falls into."""
        take, avoid = [], []
        if not self.report:
            return take, avoid
        row = dict(coin=coin, setup=setup, side=side)
        for fdef in journal.PATTERN_FEATURES:
            key, title, _, bucket = fdef
            name = bucket(row.get(key) if key in ("coin", "setup", "side") else feats.get(key))
            if name is None:
                continue
            for g in self.report["take"]:
                if g["feature"] == title and g["group"] == name:
                    take.append(f"{title}: {name}")
            for g in self.report["avoid"]:
                if g["feature"] == title and g["group"] == name:
                    avoid.append(f"{title}: {name}")
        return take, avoid

    def judge(self, coin, sig, feats, now):
        """(take?, reason, estimate). Skips only when memory clearly says this kind of setup loses."""
        self.stats["judged"] += 1
        est = self.estimate(coin, sig.setup, sig.side, feats or {}, now)
        if est["state"] != "ready":
            return True, est["text"], est
        take, avoid = self.groups_for(coin, sig.setup, sig.side, feats or {})
        est["groups_take"], est["groups_avoid"] = take, avoid
        if est["similar"] >= MIN_SIMILAR and est["avg_hi"] < 0:
            return False, (f"the brain: the {est['similar']} most similar past setups lost {est['avg_r']:+.2f}R on average, "
                           f"clearly beyond luck"), est
        if len(avoid) > len(take) and est["avg_r"] < 0:
            return False, (f"the brain: in proven losing conditions ({'; '.join(avoid[:3])}) and similar setups lost "
                           f"{est['avg_r']:+.2f}R on average"), est
        return True, "the brain agrees" if take else "the brain found no reason to skip it", est

    # ---------- exit ----------
    def exit_check(self, pos, price, now):
        """None, or the reason to bank an open trade's profit now: among similar past setups that got at least this
        far, most still ended at the stop (beyond luck)."""
        feats = pos.get("features")
        if not feats or not price:
            return None
        self.refresh(now)
        if len(self.rows) < MIN_MEMORY:
            return None
        risk = abs(pos["entry"] - float(pos.get("orig_stop", pos["stop"])))
        if risk <= 0:
            return None
        s = 1 if pos["side"] == "long" else -1
        m = s * (price - pos["entry"]) / risk
        if m < EXIT_MIN_R:
            return None
        idx = self.similar(pos.get("coin", "BTC"), pos["setup"], pos["side"], feats, k=4 * K)
        got = idx[self.best_r[idx] >= m]
        if len(got) < MIN_SIMILAR:
            return None
        w = self.w[got]
        W = float(w.sum())
        k_stop = float(w[self.res[got] == "stop"].sum())
        lo, hi = wilson(k_stop, W)
        if lo > 0.5:
            self.stats["exits"] += 1
            return (f"the brain banked +{m:.1f}R: of {len(got)} similar past setups that got this far, "
                    f"{k_stop / W:.0%} still ended at the stop")
        return None

    # ---------- an opposite signal while a trade is open ----------
    def open_value(self, pos, price, now):
        """(R if closed now after costs, expected final R if kept, similar setups used) for an open trade. The
        expectation comes from similar past setups that got at least as far as this trade is now (in profit: their
        best point reached it; in a loss: their worst point did). None when fewer than MIN_SIMILAR did."""
        cfg = self.cfg
        s = 1 if pos["side"] == "long" else -1
        exit_cost = price * pos["qty"] * (cfg["fee_pct"] + cfg["slippage_pct"]) / 100
        now_r = ((price - pos["entry"]) * pos["qty"] * s - pos["fees"] - exit_cost) / pos["risk_usd"] if pos.get("risk_usd") else 0.0
        risk = abs(pos["entry"] - float(pos.get("orig_stop", pos["stop"])))
        if risk <= 0 or not len(self.rows):
            return now_r, None, 0
        m = s * (price - pos["entry"]) / risk
        idx = self.similar(pos.get("coin", "BTC"), pos["setup"], pos["side"], pos.get("features") or {}, k=4 * K)
        got = idx[self.best_r[idx] >= m] if m >= 0 else idx[self.worst_r[idx] >= -m]
        if len(got) < MIN_SIMILAR:
            return now_r, None, len(got)
        w = self.w[got]
        return now_r, float((w * self.r[got]).sum() / w.sum()), len(got)

    def compare(self, coin, positions, price, sig, feats, now):
        """A new signal points the opposite way to open trade(s) on the same coin. ('flip' or 'keep', reason, numbers):
        flip = close the open trade(s) now and take the new one; keep = leave them open and skip the new one.
        Flip only when memory expects more from (closing now + the new trade) than from keeping what's open; while it
        is still learning, or memory is too thin to say, it keeps the open trade."""
        self.refresh(now)
        other = "short" if sig.side == "long" else "long"
        n = len(self.rows)
        if n < MIN_MEMORY:
            self.stats["kept"] += 1
            return "keep", (f"the brain: still learning ({n} of {MIN_MEMORY} finished setups) - kept the open {other} "
                            f"instead of switching to a {sig.side}"), None
        est = self.estimate(coin, sig.setup, sig.side, feats or {}, now)
        vals = [self.open_value(p, price, now) for p in positions]
        if est.get("similar", 0) < MIN_SIMILAR or any(v[1] is None for v in vals):
            self.stats["kept"] += 1
            return "keep", (f"the brain: not enough similar past setups to compare - kept the open {other} instead of "
                            f"switching to a {sig.side}"), None
        now_r = sum(v[0] for v in vals)
        keep_r = sum(v[1] for v in vals)
        flip_r = now_r + est["avg_r"]
        nums = dict(new_avg_r=round(est["avg_r"], 3), close_now_r=round(now_r, 3), keep_r=round(keep_r, 3),
                    flip_r=round(flip_r, 3), similar_new=est["similar"], similar_open=[v[2] for v in vals])
        if flip_r > keep_r:
            self.stats["flips"] += 1
            return "flip", (f"the brain switched: closing the {other} now ({now_r:+.2f}R) plus this {sig.side} (similar "
                            f"setups {est['avg_r']:+.2f}R) beats keeping the {other} (expected {keep_r:+.2f}R)"), nums
        self.stats["kept"] += 1
        return "keep", (f"the brain: kept the open {other} - expected {keep_r:+.2f}R, vs {flip_r:+.2f}R for closing it "
                        f"({now_r:+.2f}R) and taking this {sig.side} ({est['avg_r']:+.2f}R)"), nums

    def summary(self):
        n = len(self.rows)
        return dict(memory=n, need=MIN_MEMORY, ready=n >= MIN_MEMORY, skipped=self.stats["skipped"], exits=self.stats["exits"],
                    flips=self.stats.get("flips", 0), kept=self.stats.get("kept", 0),
                    take=(self.report or {}).get("take", [])[:8], avoid=(self.report or {}).get("avoid", [])[:8],
                    beliefs=dict(self.beliefs), diary=self.diary[-40:], growth=self.growth())


def _cost(price, cfg):
    return price * (2 * cfg["fee_pct"] + 2 * cfg["slippage_pct"]) / 100


# =====================================================================================================================
# The Learned Filter (b8): a Project copy whose brain works harder - it learns from its own AND Project's taken and
# untaken setups, checks its model on newer data it never trained on, and also decides WHERE to enter and exit.
# =====================================================================================================================
DEC_MARKET = ("rsi5_against", "delta_strength", "move_1h_atr1h", "volatility", "volume_ratio")
KIND_WORDS = dict(exit="close early", stop_to_be="stop to breakeven", stop_lock="lock in profit with the stop",
                  stop_tighten="tighten the stop", target_closer="bring the target closer", target_further="push the target further")
DEPTHS = (0.0, 0.1, 0.2, 0.3, 0.4)        # wait for a better entry: this many R closer to the stop
STOP_FRACS = (1.0, 0.8, 0.6)              # stop at this share of the planned distance (only ever tighter)
TARGET_FRACS = (1.0, 0.8, 0.6)            # target at this share of the planned distance (only ever closer)
Z_GRID = 3.0                              # stricter than 99%: 45 placements are compared, so luck must be ruled out harder
MODEL_MIN = 100                           # finished outcomes before the model is trained
MODEL_EDGE = 0.97                         # on newer data it must predict at least 3% better than a plain guess
CATS_MODEL = (("trend", ("with", "against", "unclear")), ("side", ("long", "short")), ("setup", ("REVERSAL", "CONTINUATION")),
              ("coin", ("BTC", "ETH", "SOL", "ZEC")), ("mode", ("range", "trending")))


def _design(feats_list, cats_list, mu, sd):
    X = np.array([[_num(f.get(k)) for k in NUMERIC] for f in feats_list], dtype=float).reshape(len(feats_list), len(NUMERIC))
    X = np.nan_to_num((X - mu) / sd, nan=0.0, posinf=0.0, neginf=0.0)
    X = np.clip(X, -4, 4)
    oh = [[1.0 if (c.get(k) == v) else 0.0 for k, vals in CATS_MODEL for v in vals] for c in cats_list]
    return np.hstack([np.ones((len(feats_list), 1)), X, np.array(oh, dtype=float).reshape(len(feats_list), -1)])


def fit_logistic(X, y, w, lam=1.0, iters=60):
    """Weighted logistic regression with a gentle penalty on big weights (Newton steps). Returns the coefficients."""
    b = np.zeros(X.shape[1])
    pen = np.full(X.shape[1], lam)
    pen[0] = 0.0                                        # don't shrink the intercept
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(X @ b, -30, 30)))
        g = X.T @ (w * (p - y)) + pen * b
        Hm = (X * (w * p * (1 - p))[:, None]).T @ X + np.diag(pen + 1e-9)
        step = np.linalg.solve(Hm, g)
        b -= step
        if np.abs(step).max() < 1e-6:
            break
    return b


def _predict(X, b):
    return 1 / (1 + np.exp(-np.clip(X @ b, -30, 30)))


class LearnedFilter(Brain):
    """The Learned Filter copy's brain. On top of Brain:
      - memory = its own setups + Project's (same signals, so twice the evidence), each setup counted once
      - a model of "does this reach the target?" trained on the older 70% and only trusted if it predicts the newer
        30% clearly better than a plain guess; then refit on everything
      - skips when the checked model expects a loss, or on Brain's rules
      - placement: tries 45 combinations of entry (wait for a better price), stop (tighter) and target (closer) on the
        100 most similar past setups and uses one only if it beats the plan beyond luck, in the older AND newer half."""

    def __init__(self, memory, cfg, others=(), path=None):
        super().__init__(memory, cfg, path)
        self.others = list(others)
        self.decision_logs = []                           # every bot's decision log (set by terminal.make_bots)
        self._dsig = None
        self.manage_stats = dict(moves=0, exits=0)
        self.model = dict(state="learning", n=0)
        self._fit_n = -1

    def on_refresh(self):
        n = len(self.rows)
        if n < MODEL_MIN:
            self.model = dict(state="learning", n=n, need=MODEL_MIN)
            return
        if self._fit_n >= 0 and n - self._fit_n < 10:   # refit after every 10 new outcomes
            return
        self._fit_n = n
        feats = [x.get("features") or {} for x in self.rows]
        y = (self.res == "target").astype(float)
        cut = int(n * 0.7)
        Xa = _design(feats, self.cats, self.mu, self.sd)
        try:
            b_tr = fit_logistic(Xa[:cut], y[:cut], self.w[:cut])
            p_te = _predict(Xa[cut:], b_tr)
            base = float((self.w[:cut] * y[:cut]).sum() / self.w[:cut].sum())
            wt = self.w[cut:]
            brier = float((wt * (p_te - y[cut:]) ** 2).sum() / wt.sum())
            brier0 = float((wt * (base - y[cut:]) ** 2).sum() / wt.sum())
            ok = brier < brier0 * MODEL_EDGE and n - cut >= 30
            self.model = dict(state="checked" if ok else "not better than guessing", n=n, n_train=cut, n_test=n - cut,
                              brier=brier, brier_guess=brier0, edge=1 - brier / brier0 if brier0 > 0 else 0.0)
            self.coef = fit_logistic(Xa, y, self.w) if ok else None
        except np.linalg.LinAlgError:
            self.model = dict(state="couldn't fit", n=n)
            self.coef = None

    def p_model(self, coin, setup, side, feats):
        if self.model.get("state") != "checked" or getattr(self, "coef", None) is None:
            return None
        x = _design([feats], [self._cat_of(dict(coin=coin, setup=setup, side=side), feats)], self.mu, self.sd)
        return float(_predict(x, self.coef)[0])

    def placement(self, idx):
        """Best (entry depth, stop share, target share) on the similar setups idx, or None if the plan is as good."""
        if len(idx) < MIN_SIMILAR:
            return None
        # no luck weights here: this replays each setup's own best/worst points, so near-misses are the very evidence
        w, res, best, worst = np.ones(len(idx)), self.res[idx], self.best_r[idx], self.worst_r[idx]
        rr0, c, r0, t = self.rr0[idx], self.cost_r[idx], self.r[idx], self.t[idx]
        m_exit = r0 * (1 + c) + c                          # the time-limit exit's move, in planned-risk units

        def sim(d, sf, tf):
            risk = sf - d + c
            tgt = tf * rr0
            filled = worst >= d if d > 0 else np.ones(len(idx), dtype=bool)
            # The memory knows each setup's best and worst point before it ended, not their order, so anything that
            # can't be told for sure goes the cautious way (a loss):
            #   reached the target: the worst point came before it -> a tighter stop would have been hit if worst >= stop
            #   hit the stop: the target counts only with the planned entry and stop (its best point came before the stop)
            #   time limit: a stop if the worst point got there; the target only with the planned entry
            early_tgt = (d == 0) & (best >= tgt)
            hit_stop = np.where(res == "target", worst >= sf,
                                np.where(res == "stop", ~((sf == 1.0) & early_tgt), worst >= sf))
            hit_tgt = ~hit_stop & np.where(res == "target", True, early_tgt)
            out = np.where(hit_stop, -1.0, np.where(hit_tgt, (tgt + d - c) / risk, (m_exit + d - c) / risk))
            return np.where(filled, out, 0.0)
        base = sim(0.0, 1.0, 1.0)
        half = len(idx) // 2
        order = np.argsort(t)
        old, new = order[:half], order[half:]
        best_c, best_gain = None, 0.0
        for d in DEPTHS:
            for sf in STOP_FRACS:
                if d >= sf - 0.2:
                    continue
                for tf in TARGET_FRACS:
                    if (d, sf, tf) == (0.0, 1.0, 1.0):
                        continue
                    diff = sim(d, sf, tf) - base
                    W = w.sum()
                    mean = float((w * diff).sum() / W)
                    var = float((w * (diff - mean) ** 2).sum() / W) * len(diff) / max(1, len(diff) - 1)
                    lo = mean - Z_GRID * math.sqrt(var / W)
                    if lo <= 0 or mean <= best_gain:
                        continue
                    m_old = float((w[old] * diff[old]).sum() / w[old].sum())
                    m_new = float((w[new] * diff[new]).sum() / w[new].sum())
                    if m_old > 0 and m_new > 0:
                        filled = float((w * ((worst >= d) if d > 0 else 1.0)).sum() / W)
                        best_c, best_gain = dict(depth_r=d, stop_frac=sf, target_frac=tf, gain_r=mean, gain_lo=lo,
                                                 fill_rate=filled, similar=len(idx)), mean
        return best_c

    def choose_target(self, idx, sig, options):
        """Which target idea (1:1, a 1h+ level, a floor/ceiling, a trendline...) the similar past setups idx say pays
        best, or None to keep the planned 1:1. options: [(price, name)] in front of each idea.
        Each past setup is replayed with the target at that distance (in its own R): it reached it if its best point
        got there before it ended; one that hit its own target first can't tell what came after, so a further target
        counts as a loss there (the cautious outcome). A change counts only if it beats the plan by more than luck
        (z = 3) on 30+ similar setups and in both the older and newer half."""
        if not options or len(idx) < MIN_SIMILAR:
            return None
        risk = abs(sig.entry - sig.stop)
        if risk <= 0:
            return None
        res, best, rr0, c, r0, t = self.res[idx], self.best_r[idx], self.rr0[idx], self.cost_r[idx], self.r[idx], self.t[idx]
        m_exit = r0 * (1 + c) + c

        def sim(x):
            hit = np.where(res == "target", x <= rr0 + 0.02, best >= x)    # 0.02R: costs make "1:1" a hair over 1
            miss = np.where(res == "time", (m_exit - c) / (1 + c), -1.0)
            return np.where(hit, (x - c) / (1 + c), miss)
        x0 = abs(sig.target - sig.entry) / risk
        base_out = sim(x0)
        order = np.argsort(t)
        half = len(idx) // 2
        old, new = order[:half], order[half:]
        pick, top = None, 0.0
        for price, name in options:
            x = abs(price - sig.entry) / risk
            if abs(x - x0) < 0.05:
                continue
            diff = sim(x) - base_out
            mean = float(diff.mean())
            sd = float(diff.std(ddof=1)) if len(diff) > 1 else 0.0
            lo = mean - Z_GRID * sd / math.sqrt(len(diff))
            if lo <= 0 or mean <= top or not (diff[old].mean() > 0 and diff[new].mean() > 0):
                continue
            pick, top = dict(price=float(price), name=name, x=x, gain_r=mean, gain_lo=lo, similar=len(idx),
                             hit_rate=float((sim(x) > 0).mean())), mean
        return pick

    def plan(self, coin, sig, feats, now):
        """Everything the Learned Filter decides for a new setup: take it or not, and where to enter and exit."""
        self.stats["judged"] += 1
        feats = feats or {}
        est = self.estimate(coin, sig.setup, sig.side, feats, now)
        plan = dict(take=True, est=est, depth_r=0.0, stop_frac=1.0, target_frac=1.0, note="")
        if est["state"] != "ready":
            plan["reason"] = est["text"]
            return plan
        take, avoid = self.groups_for(coin, sig.setup, sig.side, feats)
        est["groups_take"], est["groups_avoid"] = take, avoid
        pm = self.p_model(coin, sig.setup, sig.side, feats)
        rr = journal_rr(sig, self.cfg)
        if pm is not None:
            rest = max(1e-9, est["p_stop"] + est["p_time"])
            ps, pt = (1 - pm) * est["p_stop"] / rest, (1 - pm) * est["p_time"] / rest
            exp_r = pm * rr - ps + pt * 0.0
            est.update(p_model=pm, exp_r=exp_r, model_edge=self.model.get("edge"))
            est["text"] += f" The checked model gives {pm:.0%} for the target (expected {exp_r:+.2f}R)."
            if exp_r < 0:
                plan.update(take=False, reason=f"the brain: its checked model expects {exp_r:+.2f}R ({pm:.0%} chance of the target)")
                return plan
        if est["similar"] >= MIN_SIMILAR and est["avg_hi"] < 0:
            plan.update(take=False, reason=f"the brain: the {est['similar']} most similar past setups lost {est['avg_r']:+.2f}R "
                                           f"on average, clearly beyond luck")
            return plan
        if len(avoid) > len(take) and est["avg_r"] < 0:
            plan.update(take=False, reason=f"the brain: in proven losing conditions ({'; '.join(avoid[:3])})")
            return plan
        idx = self.similar(coin, sig.setup, sig.side, feats, k=2 * K)
        tg = self.choose_target(idx, sig, getattr(sig, "target_options", None))
        pl = None if tg else self.placement(idx)
        if tg:
            plan.update(target_price=tg["price"], target_name=tg["name"],
                        note=f"memory says: target the {tg['name']} ({tg['x']:.1f}R away) instead of 1:1 - similar setups "
                             f"reached it {tg['hit_rate']:.0%} of the time (+{tg['gain_r']:.2f}R per setup on {tg['similar']})")
            est["plan_note"] = plan["note"]
        if pl:
            bits = []
            if pl["depth_r"]:
                bits.append(f"wait for a price {pl['depth_r']:.1f}R better (similar setups gave it {pl['fill_rate']:.0%} of the time)")
            if pl["stop_frac"] < 1:
                bits.append(f"stop at {pl['stop_frac']:.0%} of the planned distance")
            if pl["target_frac"] < 1:
                bits.append(f"target at {pl['target_frac']:.0%} of the planned distance")
            plan.update(depth_r=pl["depth_r"], stop_frac=pl["stop_frac"], target_frac=pl["target_frac"],
                        note="memory says: " + ", ".join(bits) + f" (+{pl['gain_r']:.2f}R per setup on {pl['similar']} similar ones)")
            est["plan_note"] = plan["note"]
        plan["reason"] = "the brain agrees" if take else "the brain found no reason to skip it"
        return plan

    # ---------- managing an open trade from every bot's decisions ----------
    def _decisions(self, now):
        key = _mems_key(self.decision_logs)
        hit = getattr(self, "_dec_cache", None)
        if key is not None and hit is not None and hit[0] == key:
            allf, latest = hit[1]
        else:
            allf = [d for log in self.decision_logs for d in log.finished()]
            latest = max((int(d.get("done_t") or 0) for d in allf), default=0)
            if key is not None:
                self._dec_cache = (key, (allf, latest))
        decs = allf if latest <= now else [d for d in allf if int(d.get("done_t") or 0) <= now]
        sig = (len(decs), max((int(d.get("done_t") or 0) for d in decs), default=0))
        if sig != self._dsig:
            self._dsig = sig
            decs.sort(key=lambda d: d["t"])
            self.decs = decs
            num = lambda d: [d.get("r_now"), d.get("mins_in", 0) / 60, d.get("to_stop_r"), d.get("to_target_r")] + \
                            [_num((d.get("features") or {}).get(k)) for k in DEC_MARKET]
            D = np.array([num(d) for d in decs], dtype=float).reshape(len(decs), 4 + len(DEC_MARKET))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                self.dmu = np.where(np.isfinite(np.nanmean(D, axis=0)), np.nanmean(D, axis=0), 0.0) if len(decs) else 0
                sd = np.nanstd(D, axis=0) if len(decs) else 1
            self.dsd = np.where((np.asarray(sd) > 0) & np.isfinite(sd), sd, 1.0)
            self.D = (D - self.dmu) / self.dsd
            self.dcat = [(d.get("side"), d.get("coin"), (d.get("features") or {}).get("trend")) for d in decs]
            self._dcat_codes = _codes([dict(zip((0, 1, 2), c)) for c in self.dcat], [0, 1, 2])
        return self.decs

    def manage(self, pos, price, feats, now):
        """None, ("exit", why) or ("move", new_stop, new_target, why), from the decisions every bot made in similar
        moments (trade state + market numbers) and what each was worth against not acting. A kind of decision is
        used only with 30+ similar examples, a 99% range above zero, and the same result in older and newer ones."""
        decs = self._decisions(now)
        if len(decs) < MIN_MEMORY or not price:
            return None
        s = 1 if pos["side"] == "long" else -1
        entry = float(pos["entry"])
        risk = abs(entry - float(pos.get("orig_stop", pos["stop"])))
        if risk <= 0:
            return None
        feats = feats or {}
        q = np.array([s * (price - entry) / risk, (now - int(pos["entry_time"])) / 3_600_000, s * (price - pos["stop"]) / risk,
                      s * (pos["target"] - price) / risk] + [_num(feats.get(k)) for k in DEC_MARKET], dtype=float)
        diff = self.D - (q - self.dmu) / self.dsd
        ok = np.isfinite(diff)
        d = np.sqrt(np.where(ok, diff * diff, 0.0).sum(axis=1) / np.maximum(ok.sum(axis=1), 1))
        mine = (pos["side"], pos.get("coin", "BTC"), feats.get("trend"))
        dc = getattr(self, "_dcat_codes", None)
        if dc is not None and len(dc[0][0]) == len(decs):         # same sum as the line below, in one step
            m = [(dc[j][0] != dc[j][1].get(mine[j], -1)).astype(float) for j in (0, 1, 2)]
            d = d + (0.5 * m[0] + 0.5 * m[1] + 0.5 * m[2])
        else:
            d = d + np.array([0.5 * (c[0] != mine[0]) + 0.5 * (c[1] != mine[1]) + 0.5 * (c[2] != mine[2]) for c in self.dcat])
        idx = np.argsort(d, kind="stable")[:min(2 * K, len(decs))]
        by = {}
        for j in idx:
            x = decs[j]
            if x["kind"] == "hold":                       # holding beat / lost to exiting = the mirror of an exit
                by.setdefault("exit", []).append((x["t"], -x["value"], x))
            else:
                by.setdefault(x["kind"], []).append((x["t"], x["value"], x))
        best = None
        for kind, vals in by.items():
            if kind == "other" or len(vals) < MIN_SIMILAR:
                continue
            v = np.array([z[1] for z in vals])
            mean = float(v.mean())
            lo = mean - Z * float(v.std(ddof=1)) / math.sqrt(len(v))
            vals.sort(key=lambda z: z[0])
            half = len(vals) // 2
            m_old, m_new = np.mean([z[1] for z in vals[:half]]), np.mean([z[1] for z in vals[half:]])
            if lo > 0 and m_old > 0 and m_new > 0 and (best is None or mean > best[1]):
                best = (kind, mean, len(v), vals)
        if best is None:
            return None
        kind, mean, n, vals = best
        why = f"the brain: in {n} similar moments across the bots, '{KIND_WORDS[kind]}' was worth {mean:+.2f}R vs not acting"
        if kind == "exit":
            self.manage_stats["exits"] += 1
            return ("exit", why)
        new_stop = new_tgt = None
        if kind == "stop_to_be":
            new_stop = entry
        elif kind in ("stop_lock", "stop_tighten"):
            new_stop = entry + s * float(np.median([z[2]["new_stop_r"] for z in vals])) * risk
        elif kind in ("target_closer", "target_further"):
            new_tgt = entry + s * float(np.median([z[2]["new_target_r"] for z in vals])) * risk
        if new_stop is not None and not (s * (new_stop - pos["stop"]) > 0 and s * (price - new_stop) > 0):
            return None                                   # stops only tighten, and never past the price
        if new_tgt is not None and not (s * (new_tgt - price) > 0 and abs(new_tgt - pos["target"]) > 1e-12):
            return None
        self.manage_stats["moves"] += 1
        return ("move", new_stop, new_tgt, why)

    def summary(self):
        out = super().summary()
        out["model"] = self.model
        out["decisions_known"] = len(getattr(self, "decs", []))
        return out


def _mems_key(mems):
    """A fingerprint of what some memories hold right now (changes whenever one gains, loses or replaces a row).
    None if one of them isn't a list-backed memory - then nothing is cached."""
    out = []
    for m in mems:
        lst = getattr(m, "done", None)
        if lst is None:
            lst = getattr(m, "rows", None)
        if not isinstance(lst, list):
            return None
        out.append((id(m), getattr(m, "version", 0), id(lst), len(lst),
                    id(lst[0]) if lst else 0, id(lst[-1]) if lst else 0, lst[0] if lst else None, lst[-1] if lst else None))
    return out


def _codes(rows, keys):
    """Each key's values as whole-number codes (+ the code book), so 'is it the same?' can be asked of all rows at once."""
    out = {}
    for k in keys:
        ids = {}
        arr = np.fromiter((ids.setdefault(r.get(k), len(ids)) for r in rows), dtype=np.int64, count=len(rows))
        out[k] = (arr, ids)
    return out


def journal_rr(sig, cfg):
    cost = _cost(sig.entry, cfg)
    risk = abs(sig.entry - sig.stop) + cost
    return (abs(sig.target - sig.entry) - cost) / risk if risk > 0 else 0.0


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else np.nan
    except (TypeError, ValueError):
        return np.nan
