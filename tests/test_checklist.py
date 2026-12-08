import sys; import _setup
import numpy as np, backtest as B, strategy as S, strategy_vwap as V
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
c5, c15, c1h, c4h = (B.load_candles(tf) for tf in ("5m", "15m", "1h", "4h"))
t5 = c5.timestamp.to_numpy(); rng = np.random.default_rng(4)
# synthetic but varied supporting data so every branch (walls, exhaustion, delta, funding) gets exercised
delta = {int(t): float(rng.normal(0, 40)) if rng.random() > 0.03 else None for t in t5}
delta = {k: v for k, v in delta.items() if v is not None}
funding = [(int(t), float(rng.normal(0, 0.03))) for t in t5[::12]]
def book_at(t, price):
    r = np.random.default_rng(int(t) // 300_000)
    if r.random() < 0.05: return None
    rows = []
    base_b = np.floor(price / 25) * 25
    for k in range(-40, 41):
        p = base_b + 25 * k
        sd = "bid" if p < price else "ask"
        z = float(r.gamma(1.2, 6))
        if r.random() < 0.12: z += r.uniform(20, 80)
        rows.append((sd, float(p), z))
    return rows

def compare(name, ctx, idx, setups):
    mism, fired, ready_n, rr_bad = [], 0, 0, 0
    for i in idx:
        sigs = ctx.evaluate(i)
        got = {(s.setup, s.side) for s in sigs}
        cards = ctx.diagnose(i)
        ready = {(c["setup"], c["side"]) for c in cards if c["ready"]}
        fired += len(got); ready_n += len(ready)
        if got != ready: mism.append((i, got, ready))
        for c in cards:                                    # every line is True/False/None and has text
            for ch in c["checks"]:
                if ch["ok"] not in (True, False, None) or not ch["name"]: rr_bad += 1
    check(f"{name}: checklist 'ready' == bot fires, on every candle", not mism,
          f"{len(idx)} candles, {fired} signals" + (f", first mismatch {mism[0]}" if mism else ""))
    check(f"{name}: checklist well-formed", rr_bad == 0)
    return fired

idx = range(2000, len(t5) - 1)
for nm, kw in [("Bot 1 FULL RULES", {}), ("Bot 1 NO WALLS", dict(use_walls=False)),
               ("Bot 1 PRICE ONLY", dict(use_walls=False, use_delta=False, use_funding=False))]:
    ctx = S.Context(c5, c15, c1h, c4h, delta=delta, funding=funding, book_at=book_at, **kw)
    S.Context.in_hours_orig = S.Context.in_hours
    fired = compare(nm, ctx, idx, ("FVG", "SWEEP"))
    if nm == "Bot 1 FULL RULES":
        check("Bot 1 FULL RULES: synthetic book actually produced signals (walls path exercised)", fired > 0, fired)
# also outside trading hours forced on, so the deeper rules get exercised everywhere
ctx = S.Context(c5, c15, c1h, c4h, delta=delta, funding=funding, book_at=book_at)
ctx.in_hours = lambda t: True
compare("Bot 1 FULL RULES (all hours)", ctx, idx, ("FVG", "SWEEP"))
vctx = V.Context(c5)
compare("Bot 2", vctx, range(2, len(t5) - 1), ("VWAP",))
# the R:R the checklist shows is the one the signal uses
mis = 0
for i in range(2000, len(t5) - 1):
    for sg in vctx.evaluate(i):
        card = [c for c in vctx.diagnose(i) if c["side"] == sg.side][0]
        if f"{S.net_rr(sg.entry, sg.stop, sg.target, V.CONFIG):.2f}" not in card["checks"][-1]["detail"]: mis += 1
check("Bot 2: R:R shown matches the signal's", mis == 0, mis)
print(f"\n{sum(R)}/{len(R)} passed")
