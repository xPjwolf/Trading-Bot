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

    def __init__(self, memory, cfg):
        self.memory, self.cfg = memory, cfg
        self._sig = None
        self.rows, self.X, self.cats = [], None, []
        self.report = None
        self.stats = dict(skipped=0, exits=0, judged=0)

    # ---------- the memory, as numbers ----------
    def refresh(self, now):
        done = [x for x in self.memory.finished() if x.get("result") in ("target", "stop", "time")
                and int(x.get("exit_time") or 0) <= now]
        sig = (len(done), done[-1].get("exit_time") if done else 0)
        if sig == self._sig:
            return
        self._sig = sig
        self.rows = done
        f = [x.get("features") or {} for x in done]
        X = np.array([[_num(fi.get(k)) for k in NUMERIC] for fi in f], dtype=float).reshape(len(done), len(NUMERIC))
        with warnings.catch_warnings():                   # a number no setup has yet -> neutral
            warnings.simplefilter("ignore", RuntimeWarning)
            self.mu = np.nanmean(X, axis=0) if len(done) else np.zeros(len(NUMERIC))
            sd = np.nanstd(X, axis=0) if len(done) else np.ones(len(NUMERIC))
        self.sd = np.where((sd > 0) & np.isfinite(sd), sd, 1.0)
        self.mu = np.where(np.isfinite(self.mu), self.mu, 0.0)
        self.X = (X - self.mu) / self.sd
        self.cats = [self._cat_of(x, fi) for x, fi in zip(done, f)]
        self.w = np.array([luck_weight(x) for x in done], dtype=float)
        self.r = np.array([float(x["r"]) for x in done], dtype=float)
        self.res = np.array([x["result"] for x in done])
        self.risk = np.array([abs(x["entry"] - x["stop"]) for x in done], dtype=float)
        self.best_r = np.array([float(x.get("best", 0.0)) for x in done], dtype=float) / np.where(self.risk > 0, self.risk, 1.0)
        rows = [dict(f=fi, r=float(x["r"]), t=int(x["time"]), shadow=x.get("skip_kind") != "taken", coin=x.get("coin", "BTC"),
                     setup=x["setup"], side=x["side"]) for x, fi in zip(done, f)]
        rows.sort(key=lambda z: z["t"])
        self.report = journal.pattern_report(rows)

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
        for key, wt in CATEGORIC:
            v = mine.get(key)
            if v is None:
                continue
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

    def summary(self):
        n = len(self.rows)
        return dict(memory=n, need=MIN_MEMORY, ready=n >= MIN_MEMORY, skipped=self.stats["skipped"], exits=self.stats["exits"],
                    take=(self.report or {}).get("take", [])[:5], avoid=(self.report or {}).get("avoid", [])[:5])


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else np.nan
    except (TypeError, ValueError):
        return np.nan
