"""desk_swaps.py - DEV prototype (ChatGPT MD8 steps 3-4): swap events for ONE PumpSwap pool, turned into 1/5/15-second
provisional candles and reserve updates. Disabled by default and record-only: nothing in desk.py, the bots or the
terminal imports or starts it. Standard library only; the WebSocket transport lives in dev/desk_swaps_measure.py.

Why: GeckoTerminal 1m bars arrive tens of seconds to minutes after a minute closes. The pool's own program logs carry
every swap (amounts and pool reserves) within about a second, at no per-trade RPC cost (logsSubscribe on the pool).

What it does (pure functions and small classes, so they can be tested offline):
- parse_logs(): walks a transaction's log lines with a call stack and keeps only "Program data:" events emitted while
  the PumpSwap program itself is executing (any program can print "Program data:", so text alone proves nothing).
  Each event gets a key: (signature, outer instruction, inner call, event ordinal within that frame, pool), agreed
  with Grok (#408). Slot and commitment are attributes, not part of the key, so a transaction re-included in another
  slot after a fork is the same event, not a second one. Truncated logs are flagged, never guessed at.
- decode_event(): BuyEvent / SellEvent (swaps) and DepositEvent / WithdrawEvent (liquidity, never counted as swaps),
  from the stable prefix of the public pump_amm IDL. Unknown or short events are counted as undecoded.
- Swap: price in SOL per token from the pool-side amounts (fees excluded), volume in SOL (lamports / 1e9), the pool
  reserves before the swap and the predicted vault balances after it (LP fee stays in the pool, protocol and creator
  fees leave). Decimals are passed in from the mint account, never assumed.
- Candles: 1/5/15 s buckets on the on-chain block time, all "provisional". A bucket is rebuilt from its stored swaps,
  so a dropped (forked or later-failed) signature or a late swap corrects it. Seconds with no swap while the feed was
  connected are "no_trade"; seconds inside a known feed gap are "missing". roll_minute() makes 1m bars from the same
  swaps for reconciliation with GeckoTerminal's confirmed 1m bars.
- RpcBudget: shared per-method and total caps over a sliding 10 s window (SHADOW's public-RPC budget is the ceiling).
- Everything is bounded (swaps kept, keys remembered).
"""
import base64
import collections
import hashlib
import struct
import time

PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
LAMPORTS = 10 ** 9
INTERVALS = (1, 5, 15)
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(raw):
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def _disc(name):
    return hashlib.sha256(("event:" + name).encode()).digest()[:8]


EVENTS = {_disc(n): n for n in ("BuyEvent", "SellEvent", "DepositEvent", "WithdrawEvent")}


def parse_logs(logs, program=PUMPSWAP):
    """[(outer_ix, inner_call, ordinal, event bytes)] for events emitted inside `program`, plus flags.

    outer_ix counts top-level instructions (invoke [1]); inner_call counts invokes inside that instruction (0 = the
    top-level call itself), so the same program called twice in one transaction gives two distinct keys. ordinal
    counts events within their own (outer_ix, inner_call) frame (agreed with Grok, #408), not within the whole tx."""
    stack, found, flags = [], [], dict(truncated=False, foreign_data=0, bad_base64=0)
    per_frame = collections.Counter()
    outer, inner = -1, 0
    for line in logs or []:
        if line.startswith("Log truncated"):
            flags["truncated"] = True
            continue
        parts = line.split(" ")
        if len(parts) >= 4 and parts[0] == "Program" and parts[2] == "invoke":
            depth = parts[3].strip("[]")
            if depth == "1":
                outer, inner = outer + 1, 0
            else:
                inner += 1
            stack.append((parts[1], outer, inner))
        elif len(parts) >= 3 and parts[0] == "Program" and (parts[2] == "success" or parts[2].startswith("failed")):
            if stack and stack[-1][0] == parts[1]:
                stack.pop()
        elif line.startswith("Program data: "):
            if not stack or stack[-1][0] != program:
                flags["foreign_data"] += 1
                continue
            try:
                raw = base64.b64decode(line[14:], validate=True)
            except Exception:                                    # noqa: BLE001
                flags["bad_base64"] += 1
                continue
            frame = (stack[-1][1], stack[-1][2])
            found.append((frame[0], frame[1], per_frame[frame], raw))
            per_frame[frame] += 1
    return found, flags


def _u64(raw, i):
    return struct.unpack_from("<Q", raw, 8 + 8 * i)[0]


def decode_event(raw):
    """dict for a PumpSwap Buy/Sell/Deposit/Withdraw event, or None (unknown or too short)."""
    name = EVENTS.get(raw[:8])
    if name in ("BuyEvent", "SellEvent"):
        if len(raw) < 184:
            return None
        ts = struct.unpack_from("<q", raw, 8)[0]
        base, quote = _u64(raw, 1), _u64(raw, 7)
        ev = dict(kind="swap", side="buy" if name == "BuyEvent" else "sell", block_ts=ts, base=base, quote=quote,
                  pool_base_before=_u64(raw, 5), pool_quote_before=_u64(raw, 6), lp_fee=_u64(raw, 9),
                  protocol_fee=_u64(raw, 11), user_quote=_u64(raw, 13), pool=b58(raw[120:152]), user=b58(raw[152:184]))
        if len(raw) >= 360:
            ev["creator_fee"] = struct.unpack_from("<Q", raw, 352)[0]
        return ev
    if name in ("DepositEvent", "WithdrawEvent"):
        return dict(kind="liquidity", side="add" if name == "DepositEvent" else "remove",
                    block_ts=struct.unpack_from("<q", raw, 8)[0] if len(raw) >= 16 else None)
    return None


def predicted_vaults(ev):
    """(base vault, quote vault) right after the swap. LP fee stays in the pool; protocol/creator fees leave it."""
    if ev["side"] == "buy":
        return ev["pool_base_before"] - ev["base"], ev["pool_quote_before"] + ev["quote"] + ev["lp_fee"]
    return ev["pool_base_before"] + ev["base"], ev["pool_quote_before"] - ev["quote"] + ev["lp_fee"]


def price_sol(ev, base_decimals):
    """SOL per token from the pool-side amounts (fees excluded). None if amounts are zero."""
    if not ev["base"] or not ev["quote"]:
        return None
    return (ev["quote"] / LAMPORTS) / (ev["base"] / 10 ** base_decimals)


class RpcBudget:
    """Sliding 10 s window: per-method caps and one total cap. take() is False when either is used up."""

    def __init__(self, per_method, total, window=10.0, clock=time.monotonic):
        self.per_method, self.total, self.window, self.clock = dict(per_method), total, window, clock
        self.calls = collections.deque()
        self.refused = collections.Counter()

    def take(self, method):
        now = self.clock()
        while self.calls and now - self.calls[0][0] >= self.window:
            self.calls.popleft()
        used = sum(1 for _, m in self.calls if m == method)
        if method not in self.per_method or used >= self.per_method[method] or len(self.calls) >= self.total:
            self.refused[method] += 1
            return False
        self.calls.append((now, method))
        return True


class FeedLink:
    """Connection state for the subscription: reconnect delays (1 s doubling to 30 s, reset once up) and the feed gap
    each outage leaves in the SwapBook (block-time seconds, so those seconds read as missing, never no_trade)."""

    def __init__(self, book, first=1.0, cap=30.0):
        self.book, self.first, self.cap = book, first, cap
        self.delay, self.down_since, self.reconnects = first, None, 0

    def up(self, ts):
        if self.down_since is not None:
            self.book.feed_gap(int(self.down_since), int(ts) + 1)
            self.reconnects += 1
        else:
            self.book.feed_up(int(ts) + 1)
        self.down_since, self.delay = None, self.first

    def down(self, ts):
        """Returns how long to wait before the next connection attempt."""
        if self.down_since is None:
            self.down_since = ts
        wait, self.delay = self.delay, min(self.delay * 2, self.cap)
        return wait


class SwapBook:
    """Swaps for one pool, deduplicated by event key, with candles rebuilt from the stored swaps."""

    def __init__(self, pool, base_decimals, quote_mint=WSOL, max_swaps=200_000, clock=time.time):
        self.pool, self.dec, self.quote_mint, self.clock = pool, base_decimals, quote_mint, clock
        self.swaps = collections.OrderedDict()          # key -> swap dict
        self.max_swaps = max_swaps
        self.gaps = []                                  # (from_ts, to_ts) seconds the feed was not connected
        self.connected_from = None
        self.counts = collections.Counter()
        self.seq = 0                                    # arrival order: within a slot, the best order we have

    # --- intake -------------------------------------------------------------------------------------------------
    def add_tx(self, slot, signature, err, logs, received=None):
        """Feed one logsSubscribe notification. Returns the new swaps (possibly none)."""
        received = self.clock() if received is None else received
        self.counts["notifications"] += 1
        if err is not None:
            self.counts["failed_tx"] += 1
            return []
        found, flags = parse_logs(logs)
        if flags["truncated"]:
            self.counts["truncated_tx"] += 1
        self.counts["foreign_data"] += flags["foreign_data"]
        new, swaps_in_tx = [], 0
        for outer, inner, ordinal, raw in found:
            ev = decode_event(raw)
            if ev is None:
                self.counts["undecoded_events"] += 1
                continue
            if ev["kind"] == "liquidity":
                self.counts["liquidity_" + ev["side"]] += 1
                continue
            if ev["pool"] != self.pool:
                self.counts["other_pool_events"] += 1
                continue
            key = (signature, outer, inner, ordinal, ev["pool"])
            if key in self.swaps:
                self.counts["duplicates"] += 1
                if self.swaps[key]["slot"] != slot:
                    self.counts["reincluded_other_slot"] += 1
                    self.swaps[key]["slot"] = slot      # latest slot wins; still one event
                continue
            self.seq += 1
            ev.update(key=key, slot=slot, signature=signature, received=received, seq=self.seq,
                      price=price_sol(ev, self.dec), vol_sol=ev["quote"] / LAMPORTS)
            if ev["price"] is None:
                self.counts["zero_amount_swaps"] += 1
                continue
            self.swaps[key] = ev
            swaps_in_tx += 1
            new.append(ev)
        if swaps_in_tx > 1:
            self.counts["multi_swap_tx"] += 1
        while len(self.swaps) > self.max_swaps:
            self.swaps.popitem(last=False)
        self.counts["swaps"] += len(new)
        return new

    def drop_signature(self, signature):
        """A signature that was rolled back (fork) or later found failed: remove its swaps. Returns how many."""
        keys = [k for k in self.swaps if k[0] == signature]
        for k in keys:
            del self.swaps[k]
        self.counts["dropped_swaps"] += len(keys)
        return len(keys)

    def feed_up(self, ts):
        self.connected_from = ts if self.connected_from is None else self.connected_from

    def feed_gap(self, start_ts, end_ts):
        """The subscription was down between these block times: those seconds are missing, not no-trade."""
        if end_ts > start_ts:
            self.gaps.append((start_ts, end_ts))

    # --- candles ------------------------------------------------------------------------------------------------
    def _state(self, t0, t1):
        if self.connected_from is None or t1 <= self.connected_from:
            return "missing"
        if any(a < t1 and t0 < b for a, b in self.gaps):
            return "missing"
        return "no_trade"

    def candles(self, interval, start_ts, end_ts):
        """Buckets [start, end) of `interval` s: dict(t, o, h, l, c, v_sol, n, kind) with kind provisional (has swaps),
        no_trade (feed up, no swap) or missing (feed down or not started). Prices in SOL per token."""
        if interval not in INTERVALS + (60,):
            raise ValueError("interval")
        by = collections.defaultdict(list)
        for ev in self.swaps.values():
            if start_ts <= ev["block_ts"] < end_ts:
                by[ev["block_ts"] // interval * interval].append(ev)
        out = []
        t = start_ts // interval * interval
        while t < end_ts:
            evs = sorted(by.get(t, []), key=order)
            if evs:
                ps = [e["price"] for e in evs]
                out.append(dict(t=t, o=ps[0], h=max(ps), l=min(ps), c=ps[-1], v_sol=sum(e["vol_sol"] for e in evs),
                                n=len(evs), kind="provisional", unit="SOL"))
            else:
                out.append(dict(t=t, o=None, h=None, l=None, c=None, v_sol=0.0, n=0, kind=self._state(t, t + interval),
                                unit="SOL"))
            t += interval
        return out

    def roll_minute(self, start_ts, end_ts):
        return self.candles(60, start_ts, end_ts)


def order(ev):
    """Execution order proxy: slot, then arrival order of the notification, then position inside the transaction."""
    return ev["slot"], ev["seq"], ev["key"][1], ev["key"][2], ev["key"][3]


def final_in_slot(swaps):
    """The swap that leaves a slot's final reserves: the one whose predicted after-state is no other swap's
    before-state (follows the reserve chain, so it doesn't depend on arrival order). None if ambiguous."""
    befores = {(e["pool_base_before"], e["pool_quote_before"]) for e in swaps}
    ends = [e for e in swaps if predicted_vaults(e) not in befores]
    return ends[0] if len(ends) == 1 else None


def reconcile_minutes(ours, provider, close_tol_pct=0.5, vol_tol_pct=1.0):
    """Compare our 1m bars with confirmed provider 1m bars ({t: (o, h, l, c, v_sol)}). Returns counts + diffs."""
    res = collections.Counter()
    close_d, vol_d = [], []
    for b in ours:
        p = provider.get(b["t"])
        if b["kind"] == "missing":
            res["ours_missing"] += 1
            continue
        if p is None:
            res["provider_absent_" + b["kind"]] += 1
            continue
        if b["kind"] == "no_trade":
            res["we_no_trade_provider_has_bar" if p[4] > 0 else "both_no_trade"] += 1
            continue
        res["matched"] += 1
        cd = abs(b["c"] - p[3]) / p[3] * 100 if p[3] else None
        vd = abs(b["v_sol"] - p[4]) / max(b["v_sol"], p[4]) * 100 if (b["v_sol"] or p[4]) else 0.0
        if cd is not None:
            close_d.append(cd)
            res["close_within_tol"] += cd <= close_tol_pct
        vol_d.append(vd)
        res["volume_within_tol"] += vd <= vol_tol_pct
    return dict(res), close_d, vol_d
