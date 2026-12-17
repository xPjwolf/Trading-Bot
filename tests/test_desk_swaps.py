"""desk_swaps.py (DEV prototype, MD8 steps 3-4): PumpSwap swap events from program logs into deduplicated swaps and
1/5/15 s provisional candles. All offline with synthetic log lines and event bytes; no network."""
import _setup  # noqa: F401  (test guard + repo path)
import base64, struct  # noqa: E402
import desk_swaps as ds  # noqa: E402

R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)

POOL = bytes(range(1, 33))
POOL58 = ds.b58(POOL)
OTHER = bytes(range(2, 34))
USER = bytes([7]) * 32


def swap_bytes(side, ts, base, quote, pb, pq, lp=10, prot=20, pool=POOL, creator_fee=None):
    vals = [ts, base, 0, 0, 0, pb, pq, quote, 25, lp, 5, prot, quote + lp, quote + lp + prot]
    raw = ds._disc("BuyEvent" if side == "buy" else "SellEvent") + struct.pack("<q", vals[0])
    raw += b"".join(struct.pack("<Q", v) for v in vals[1:]) + pool + USER + bytes(32 * 5)
    if creator_fee is not None:
        raw += struct.pack("<QQ", 30, creator_fee)
    return raw


def logs_for(*events, program=ds.PUMPSWAP, truncated=False, foreign=None):
    lines = ["Program ComputeBudget111111111111111111111111111111 invoke [1]",
             "Program ComputeBudget111111111111111111111111111111 success",
             f"Program {program} invoke [1]"]
    for raw in events:
        lines.append("Program data: " + base64.b64encode(raw).decode())
    if foreign is not None:
        lines += ["Program Evil1111111111111111111111111111111111 invoke [2]",
                  "Program data: " + base64.b64encode(foreign).decode(),
                  "Program Evil1111111111111111111111111111111111 success"]
    if truncated:
        lines.append("Log truncated")
    lines.append(f"Program {program} success")
    return lines


T = 1_700_000_000
ev1 = swap_bytes("buy", T, 1_000_000, 2_000_000_000, 10**12, 10**11)
d = ds.decode_event(ev1)
check("a BuyEvent decodes side, amounts, reserves, pool and block time",
      d and d["side"] == "buy" and d["base"] == 1_000_000 and d["quote"] == 2_000_000_000 and d["pool"] == POOL58
      and d["block_ts"] == T and d["pool_quote_before"] == 10**11, d)
check("price is SOL per token from pool-side amounts with the mint's decimals",
      abs(ds.price_sol(d, 6) - 2.0) < 1e-12 and abs(ds.price_sol(d, 9) - 2000.0) < 1e-9)
check("a buy's predicted vaults: base out, quote in plus LP fee (protocol fee leaves)",
      ds.predicted_vaults(d) == (10**12 - 1_000_000, 10**11 + 2_000_000_000 + 10))
s = ds.decode_event(swap_bytes("sell", T, 5, 100, 10**12, 10**11))
check("a sell's predicted vaults: base in, quote out minus LP fee", ds.predicted_vaults(s) == (10**12 + 5, 10**11 - 100 + 10))
check("creator fee read only when the event is long enough",
      ds.decode_event(swap_bytes("buy", T, 1, 1, 1, 1, creator_fee=77))["creator_fee"] == 77 and "creator_fee" not in d)
check("a short or unknown event is not decoded", ds.decode_event(ev1[:100]) is None and ds.decode_event(b"\0" * 300) is None)
dep = ds.decode_event(ds._disc("DepositEvent") + struct.pack("<q", T) + bytes(64))
check("liquidity add/remove events are liquidity, never swaps", dep and dep["kind"] == "liquidity" and dep["side"] == "add")

found, flags = ds.parse_logs(logs_for(ev1, foreign=swap_bytes("buy", T, 9, 9, 9, 9)))
check("'Program data' printed by another program is rejected (only PumpSwap's own frame counts)",
      len(found) == 1 and flags["foreign_data"] == 1, flags)
cpi = ["Program Router1111111111111111111111111111111111 invoke [1]",
       "Program data: " + base64.b64encode(b"router-event-bytes").decode(),
       f"Program {ds.PUMPSWAP} invoke [2]",
       "Program data: " + base64.b64encode(ev1).decode(),
       f"Program {ds.PUMPSWAP} success",
       f"Program {ds.PUMPSWAP} invoke [2]",
       "Program data: " + base64.b64encode(ev1).decode(),
       "Program data: " + base64.b64encode(ev1).decode(),
       f"Program {ds.PUMPSWAP} success",
       "Program Router1111111111111111111111111111111111 success"]
found, flags = ds.parse_logs(cpi)
check("event ordinal counts within its own (outer, inner) frame, not the whole transaction",
      [(o, i, n) for o, i, n, _ in found] == [(0, 1, 0), (0, 2, 0), (0, 2, 1)] and flags["foreign_data"] == 1,
      [(o, i, n) for o, i, n, _ in found])
found, flags = ds.parse_logs(logs_for(ev1, truncated=True))
check("truncated logs are flagged", flags["truncated"])
check("outer instruction index counts top-level invokes", found[0][0] == 1)

book = ds.SwapBook(POOL58, 6, clock=lambda: T + 1)
book.feed_up(T - 100)
new = book.add_tx(10, "sigA", None, logs_for(ev1))
check("one swap is stored with its key (signature, outer, inner, ordinal-in-frame, pool); slot is an attribute",
      len(new) == 1 and new[0]["key"] == ("sigA", 1, 0, 0, POOL58) and new[0]["slot"] == 10)
check("redelivery of the same transaction is a no-op (counted duplicate)",
      book.add_tx(10, "sigA", None, logs_for(ev1)) == [] and book.counts["duplicates"] == 1 and len(book.swaps) == 1)
check("the same transaction re-included in another slot (fork) is the same event, not a second one",
      book.add_tx(15, "sigA", None, logs_for(ev1)) == [] and len(book.swaps) == 1
      and book.counts["reincluded_other_slot"] == 1 and book.swaps[("sigA", 1, 0, 0, POOL58)]["slot"] == 15)
book.swaps[("sigA", 1, 0, 0, POOL58)]["slot"] = 10
check("a failed transaction adds no swap", book.add_tx(11, "sigF", {"InstructionError": [0, "x"]}, logs_for(ev1)) == []
      and book.counts["failed_tx"] == 1)
check("another pool's event is ignored", book.add_tx(12, "sigO", None, logs_for(swap_bytes("buy", T, 1, 1, 1, 1, pool=OTHER))) == []
      and book.counts["other_pool_events"] == 1)
ev2 = swap_bytes("sell", T + 3, 1_000_000, 1_000_000_000, 10**12, 10**11)
book.add_tx(13, "sigB", None, logs_for(ev1, ev2))
check("two swaps in one transaction are both kept and counted as multi-swap",
      book.counts["multi_swap_tx"] == 1 and len(book.swaps) == 3)

c1 = book.candles(1, T, T + 5)
check("1 s candles: swaps give provisional bars in SOL", c1[0]["kind"] == "provisional" and c1[0]["n"] == 2
      and c1[0]["unit"] == "SOL" and abs(c1[0]["c"] - 2.0) < 1e-12)
check("...a connected second without swaps is no_trade, not missing", c1[1]["kind"] == "no_trade" and c1[1]["c"] is None)
c5 = book.candles(5, T, T + 5)
check("5 s candle: open, close, high, low, volume over its swaps",
      c5[0]["n"] == 3 and c5[0]["c"] == 1.0 and c5[0]["h"] == 2.0 and c5[0]["l"] == 1.0 and abs(c5[0]["v_sol"] - 5.0) < 1e-9)
book.drop_signature("sigB")
c5 = book.candles(5, T, T + 5)
check("dropping a rolled-back signature rebuilds the candle without it", c5[0]["n"] == 1 and c5[0]["c"] == 2.0)
book.add_tx(9, "late", None, logs_for(swap_bytes("sell", T + 2, 2_000_000, 1_000_000_000, 10**12, 10**11)))
check("a late swap lands in its own (older) bucket", book.candles(1, T + 2, T + 3)[0]["n"] == 1)
book.feed_gap(T + 10, T + 20)
cg = book.candles(1, T + 9, T + 21)
check("seconds inside a feed gap are missing; outside it no_trade",
      cg[0]["kind"] == "no_trade" and all(b["kind"] == "missing" for b in cg[1:11]) and cg[11]["kind"] == "no_trade")
check("before the feed started, buckets are missing", book.candles(1, T - 200, T - 199)[0]["kind"] == "missing")
try:
    book.candles(7, T, T + 7); bad = False
except ValueError:
    bad = True
check("unsupported intervals are refused", bad)

a = ds.decode_event(swap_bytes("buy", T, 10, 100, 1000, 5000)); a.update(slot=1, seq=1, key=("x", 0, 0, 0, POOL58))
b = dict(ds.decode_event(swap_bytes("sell", T, 5, 50, *ds.predicted_vaults(a))), slot=1, seq=2, key=("y", 0, 0, 0, POOL58))
check("the slot's final swap follows the reserve chain, not arrival order",
      ds.final_in_slot([b, a]) is b and ds.final_in_slot([a]) is a)

fb = ds.SwapBook(POOL58, 6)
link = ds.FeedLink(fb)
link.up(T)
waits = [link.down(T + 50 + i) for i in range(7)]
check("reconnect delays double from 1 s and cap at 30 s", waits == [1, 2, 4, 8, 16, 30, 30], waits)
link.up(T + 120)
check("a reconnection records the outage as a feed gap and resets the delay",
      fb.gaps == [(T + 50, T + 121)] and link.delay == 1 and link.reconnects == 1, fb.gaps)
fb.add_tx(1, "g1", None, logs_for(swap_bytes("buy", T + 130, 10**6, 10**9, 10**12, 10**11)))
kinds = [b["kind"] for b in fb.candles(1, T + 10, T + 131)]
check("seconds before the outage are no_trade, during it missing, after it no_trade/provisional",
      kinds[0] == "no_trade" and set(kinds[40:111]) == {"missing"} and kinds[111] == "no_trade" and kinds[-1] == "provisional")
check("no outage, no gap: a first connection only starts the feed", ds.FeedLink(ds.SwapBook(POOL58, 6)).book.gaps == [])

clock = [0.0]
bud = ds.RpcBudget({"getTransaction": 2, "getSignaturesForAddress": 1}, total=3, clock=lambda: clock[0])
got = [bud.take("getTransaction") for _ in range(3)]
check("per-method cap holds within 10 s", got == [True, True, False])
check("total cap holds across methods", bud.take("getSignaturesForAddress") and not bud.take("getSignaturesForAddress"))
check("a method without a cap is refused", not bud.take("getBlock") and bud.refused["getBlock"] == 1)
clock[0] = 10.0
check("the window slides: calls are allowed again after 10 s", bud.take("getTransaction"))

ours = [dict(t=0, c=1.0, v_sol=2.0, kind="provisional"), dict(t=60, c=None, v_sol=0, kind="no_trade"),
        dict(t=120, c=None, v_sol=0, kind="missing"), dict(t=180, c=1.0, v_sol=1.0, kind="provisional")]
rec, cd, vd = ds.reconcile_minutes(ours, {0: (1, 1, 1, 1.002, 2.0), 60: (1, 1, 1, 1, 3.0)})
check("1m reconciliation separates matched, provider-has-trades-we-don't, our missing and provider-absent",
      rec.get("matched") == 1 and rec.get("we_no_trade_provider_has_bar") == 1 and rec.get("ours_missing") == 1
      and rec.get("provider_absent_provisional") == 1 and rec.get("close_within_tol") == 1, rec)

print(f"{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
