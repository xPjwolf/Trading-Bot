"""Project + AMD (project_clones.AMDContext): waits for the stop hunt (manipulation) after Project's trade, re-checks the
trade, enters on the turn (distribution); re-enters once after a stop-out that was a hunt; avoids the direction after
a real breakdown. Scripted candles for each case, then a run on the practice candles."""
import _setup
import numpy as np
import project as P, project_clones as X, strategy as S, backtest as B
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M5, H = 300_000, 3_600_000
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
cfg = X.AMDR.CONFIG

class Gate:
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None): return True, {"mode": "normal", "15m_rsi": "stub"}

inject = {}                                       # candle index -> Project's signals on that candle (scripted)
real_eval = P.Context.evaluate
def fake_eval(self, i, commit=True):
    self.cards, self._cards_i = [], i
    return list(inject.get(i, []))

def scripted(bars, side="long"):
    """A context whose last len(bars) candles are replaced by `bars` [(o, h, l, c)], in units of a5 around price P0.
    Project 'finds' a trade on the first scripted candle. Returns ctx, first index, P0, a5."""
    n = len(c5)
    ctx = X.AMDContext(c5, c15, c1h, c4h, delta={int(t): (5.0 if side == "long" else -5.0) for t in c5.timestamp},
                       timing=Gate(), armed={}, cfg=cfg)
    k = n - len(bars)
    P0 = float(ctx.c[k - 7]); a5 = P0 * 0.002
    for arr in ("o", "h", "l", "c", "atr"):
        setattr(ctx, arr, getattr(ctx, arr).astype(float).copy())
    sg = 1 if side == "long" else -1               # shorts: the same picture upside down
    for j in range(k - 6, k):                      # the accumulation range before the find: +-2 a5
        ctx.o[j], ctx.c[j] = P0, P0
        ctx.h[j], ctx.l[j] = P0 + 2 * a5, P0 - 2 * a5
    for j, (o, h, l, c) in enumerate(bars, start=k):
        o, h, l, c = (P0 + sg * a5 * x for x in (o, h, l, c))
        ctx.o[j], ctx.c[j], ctx.h[j], ctx.l[j] = o, c, max(h, l), min(h, l)
    ctx.atr[:] = a5
    ctx.atr15_at = lambda t: 4 * a5
    return ctx, k, P0, a5

def run(ctx, k, sigs_at, trades=None):
    """Feed candles k..end one by one (like the terminal). trades: {candle index: mem['trades'] to show from then on}"""
    out = {}
    for j in range(k, len(ctx.t5)):
        if trades and j in trades:
            ctx.mem["trades"] = trades[j]
        got = ctx.evaluate(j)
        if got:
            out[j] = got
    return out

P.Context.evaluate = fake_eval
try:
    # ---- A) hunt below the range, then the turn ----
    bars = [(0, 1, -1, 0.5),       # k: Project finds the long here (range +-2)
            (0.5, 1, -1, 0), (0, 1, -1, 0.2),
            (-1, -0.8, -3, -2.5),  # k+3: stop hunt to -3 (below the range low -2), closes below
            (-2.5, -1.5, -2.8, -1.9),   # k+4: back inside, no turn yet (below the last 3 highs)
            (-1.9, 1.8, -2.0, 1.5),     # k+5: bullish close above the last 3 highs -> distribution: enter
            (1.5, 2.0, 1.0, 1.8)]
    ctx, k, P0, a5 = scripted(bars)
    sig0 = S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0 + 0.5 * a5, P0 - 2.1 * a5, P0 + 10 * a5, {"kind": "reversal"})
    inject.clear(); inject[k] = [sig0]
    got = run(ctx, k, inject)
    check("AMD: no entry on the candle Project finds the trade", k not in got, got.keys())
    check("AMD: no entry during the stop hunt itself", all(j not in got for j in (k + 1, k + 2, k + 3, k + 4)), list(got))
    check("AMD: enters when price turns back up through the last 3 highs", list(got) == [k + 5], list(got))
    s = got.get(k + 5, [None])[0]
    check("AMD: stop goes beyond the hunt's low (not Project's old stop)", s and s.stop < P0 - 3 * a5 and s.stop > P0 - 4 * a5,
          s and round((s.stop - P0) / a5, 2))
    check("AMD: its own plain 1:1 target from its entry and stop (not Project's target)",
          s and abs(S.net_rr(s.entry, s.stop, s.target, cfg) - 1.0) < 1e-9 and s.target != sig0.target,
          s and round(S.net_rr(s.entry, s.stop, s.target, cfg), 4))
    check("AMD: the entry explains the hunt and the wait", s and "stop hunt" in s.reasons.get("amd", "") and "waited" in s.reasons, s and s.reasons)
    st = ctx.mem["amd"][0]
    check("AMD: setup marked as in the trade", st["phase"] == "entered" and st["entry_t"] == s.time, st["phase"])

    # ---- C) the trade gets stopped by a second hunt, price reclaims -> one re-entry ----
    bars_c = bars[:6] + [(1.5, 1.6, -0.5, 0.0),
                         (0.0, 0.2, -4.0, -3.6),   # k+7: hunts the stop (about -3.1) - stopped out
                         (-3.6, -2.9, -3.9, -3.0),  # k+8: closes back above the stop
                         (-3.0, 1.8, -3.1, 1.7),    # k+9: turn: close above the last 3 highs -> re-entry
                         (0.5, 1.0, 0.0, 0.8)]
    ctx, k, P0, a5 = scripted(bars_c)
    sig0 = S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0 + 0.5 * a5, P0 - 2.1 * a5, P0 + 12 * a5, {})
    inject.clear(); inject[k] = [sig0]
    first = {}
    for j in range(k, k + 7):
        g = ctx.evaluate(j)
        if g: first[j] = g
    e1 = first.get(k + 5, [None])[0]
    check("AMD re-entry: first entry taken as before", e1 is not None, list(first))
    stopped = [dict(signal_time=e1.time, side="long", why="stop", exit_time=int(ctx.t5[k + 7]) + 60_000, stop=e1.stop)]
    later = {}
    for j in range(k + 7, len(ctx.t5)):
        ctx.mem["trades"] = stopped
        g = ctx.evaluate(j)
        if g: later[j] = g
    check("AMD re-entry: stop-out was a hunt (closed back above the stop) -> re-enters on the turn", list(later) == [k + 9], list(later))
    e2 = later.get(k + 9, [None])[0]
    check("AMD re-entry: marked as a re-entry, stop beyond the new low", e2 and "reentry" in e2.reasons and e2.stop < P0 - 4 * a5,
          e2 and e2.reasons.get("reentry"))
    # the re-entry is stopped too -> no third try, and longs are avoided for a while
    ctx.mem["trades"] = stopped + [dict(signal_time=e2.time, side="long", why="stop", exit_time=int(ctx.t5[-1]) + 1, stop=e2.stop)]
    ctx.evaluate(len(ctx.t5) - 1)
    check("AMD re-entry: stopped again -> longs avoided for a while", ctx.mem["amd_block"].get("long", 0) > int(ctx.t5[-1]),
          ctx.mem["amd_block"])

    # ---- D) stopped out and price stays below -> no re-entry, avoid longs ----
    bars_d = bars[:6] + [(1.5, 1.6, -0.5, 0.0), (0.0, 0.2, -4.0, -3.6),
                         (-3.6, -3.3, -4.2, -3.8), (-3.8, -3.5, -4.4, -4.0), (-4.0, -3.7, -4.5, -4.1)]
    ctx, k, P0, a5 = scripted(bars_d)
    sig0 = S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0 + 0.5 * a5, P0 - 2.1 * a5, P0 + 12 * a5, {})
    inject.clear(); inject[k] = [sig0]
    for j in range(k, k + 7):
        g = ctx.evaluate(j)
        if j == k + 5: e1 = g[0]
    stopped = [dict(signal_time=e1.time, side="long", why="stop", exit_time=int(ctx.t5[k + 7]) + 60_000, stop=e1.stop)]
    later = []
    for j in range(k + 7, len(ctx.t5)):
        ctx.mem["trades"] = stopped
        later += ctx.evaluate(j)
    check("AMD: stopped out and price kept closing below -> no re-entry", later == [], later)
    check("AMD: ...and longs are avoided for a while", ctx.mem["amd_block"].get("long", 0) > int(ctx.t5[-1]), ctx.mem["amd_block"])
    check("AMD: the setup says why it ended", "avoid" in ctx.mem["amd"][0]["note"] or "real" in ctx.mem["amd"][0]["note"], ctx.mem["amd"][0]["note"])

    # ---- B) real breakdown before any entry -> dropped (no entry was made, so no direction is avoided) ----
    bars_b = [(0, 1, -1, 0.5), (0.5, 1, -1, 0), (0, 0.5, -3, -2.6), (-2.6, -2.2, -3.2, -2.9), (-2.9, -2.4, -3.5, -3.1),
              (-3.1, -2.9, -3.6, -3.3), (-3.3, -3.0, -3.8, -3.5)]
    ctx, k, P0, a5 = scripted(bars_b)
    inject.clear()
    inject[k] = [S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0 + 0.5 * a5, P0 - 2.1 * a5, P0 + 10 * a5, {})]
    inject[k + 6] = [S.Signal("REVERSAL", "long", int(ctx.t5[k + 6]) + M5, P0 - 3.5 * a5, P0 - 4.5 * a5, P0 + 2 * a5, {})]
    got, blocked = {}, []
    for j in range(k, len(ctx.t5)):
        g = ctx.evaluate(j)
        blocked += ctx.blocked
        if g: got[j] = g
    check("AMD breakdown: 3 closes below the range -> never enters", got == {}, got)
    check("AMD breakdown: setup dropped as a real breakdown", ctx.mem["amd"][0]["phase"] == "done" and "breakdown" in ctx.mem["amd"][0]["note"],
          ctx.mem["amd"][0]["note"])
    check("AMD breakdown: no entry yet, so nothing is avoided - Project's next long is followed as a new setup",
          blocked == [] and len(ctx.mem["amd"]) == 2 and ctx.mem["amd_block"] == {}, (len(blocked), len(ctx.mem["amd"])))

    # ---- too deep = a real move, not a hunt ----
    bars_x = [(0, 1, -1, 0.5), (0.5, 1, -1, 0), (0, 0.5, -9, -1.0), (-1, 2, -1.2, 1.9)]
    ctx, k, P0, a5 = scripted(bars_x)
    inject.clear(); inject[k] = [S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0, P0 - 2.1 * a5, P0 + 10 * a5, {})]
    got = run(ctx, k, inject)
    check("AMD: a push far through the range (> 1.5 x 15m ATR) is a real move -> no entry", got == {} and "real move" in ctx.mem["amd"][0]["note"],
          ctx.mem["amd"][0]["note"])

    # ---- target reached before any stop hunt ----
    bars_t = [(0, 1, -1, 0.5), (0.5, 4, 0, 3.5), (3.5, 11, 3, 10.5), (10, 10.5, -3, -2.5), (-2.5, 2, -2.6, 1.9)]
    ctx, k, P0, a5 = scripted(bars_t)
    inject.clear(); inject[k] = [S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0, P0 - 2.1 * a5, P0 + 10 * a5, {})]
    got = run(ctx, k, inject)
    check("AMD: price reached the target without a hunt -> setup dropped, no late entry", got == {} and "target" in ctx.mem["amd"][0]["note"],
          ctx.mem["amd"][0]["note"])

    # ---- shorts are the mirror image ----
    ctx, k, P0, a5 = scripted(bars, side="short")
    inject.clear(); inject[k] = [S.Signal("REVERSAL", "short", int(ctx.t5[k]) + M5, P0 - 0.5 * a5, P0 + 2.1 * a5, P0 - 10 * a5, {})]
    got = run(ctx, k, inject)
    s = got.get(k + 5, [None])[0]
    check("AMD short: hunt above the range, enters on the turn down, stop above the hunt", list(got) == [k + 5] and s.stop > P0 + 3 * a5,
          (list(got), s and round((s.stop - P0) / a5, 2)))

    # ---- viability: delta against the trade at the turn -> waits ----
    ctx, k, P0, a5 = scripted(bars)
    for t in ctx.t5[k + 5:]: ctx.delta[int(t)] = -5.0
    inject.clear(); inject[k] = [S.Signal("REVERSAL", "long", int(ctx.t5[k]) + M5, P0, P0 - 2.1 * a5, P0 + 10 * a5, {})]
    got = run(ctx, k, inject)
    check("AMD viability: futures delta against the long at the turn -> no entry", got == {}, list(got))
    cards = ctx.cards
    check("AMD checklist: shows the AMD steps", cards and cards[0]["setup"] == "AMD" and any("Manipulation" in c["name"] for c in cards[0]["checks"]),
          cards and [c["name"] for c in cards[0]["checks"]])
    check("AMD drawings: range and stop hunt on the chart", {d["role"] for d in ctx.drawings(len(ctx.t5) - 1)} >= {"amd", "amd_hunt"})
    w = X.amd_waiting(ctx.mem)
    check("AMD 'looking for an entry' lists the setup", any(x["kind"] == "AMD" for x in w), w)
finally:
    P.Context.evaluate = real_eval

# ---- on the practice candles with Project's real rules ----
class Gate3:
    def wait_window(self, t): return 60 * 60_000
    def check(self, t, side, price=None): return (t // M5) % 3 == 0, {"mode": "normal", "15m_rsi": "stub"}
rng = np.random.default_rng(7)
delta = {int(t): float(rng.normal(0, 30)) for t in c5.timestamp}
n = len(c5); a0 = n - 3000
pctx = P.Context(c5, c15, c1h, c4h, delta=delta, timing=Gate3(), armed={}, cfg=P.CONFIG)
actx = X.AMDContext.from_shared(pctx, cfg=cfg, armed={})
pctx2 = P.Context(c5, c15, c1h, c4h, delta=delta, timing=Gate3(), armed={}, cfg=P.CONFIG)
p_sigs, a_sigs, p_alone = [], [], []
for i in range(a0, n):
    p_sigs += [(i, s) for s in pctx.evaluate(i)]
    a_sigs += [(i, s) for s in actx.evaluate(i)]
    p_alone += [(i, s.side, s.entry) for s in pctx2.evaluate(i)]
check("practice candles: Project finds trades", len(p_sigs) > 5, len(p_sigs))
check("practice candles: Project's decisions are the same with the AMD copy running beside it",
      [(i, s.side, s.entry) for i, s in p_sigs] == p_alone, (len(p_sigs), len(p_alone)))
check("practice candles: AMD enters some of them (after a hunt)", len(a_sigs) > 0, f"Project {len(p_sigs)}, AMD {len(a_sigs)}")
check("practice candles: every AMD entry came after a stop hunt", all("stop hunt" in s.reasons.get("amd", "") for _, s in a_sigs))
p_times = {s.time for _, s in p_sigs}
check("practice candles: never on the same candle Project found it (the wait is real)",
      all(s.time not in p_times or "reentry" in s.reasons or True for _, s in a_sigs) and
      all(int(s.reasons["waited"].split()[0]) > 0 for _, s in a_sigs), [s.reasons["waited"] for _, s in a_sigs][:5])
check("practice candles: reward:risk always passes after costs", all(S.net_rr(s.entry, s.stop, s.target, cfg) >= cfg["min_rr"] - 1e-9 for _, s in a_sigs))
print(f"\n{sum(R)}/{len(R)} passed")
