"""desk_swaps_measure.py - DEV measurement for MD8 steps 3-4: one PumpSwap pool, read-only, public endpoints, $0.

    python dev/desk_swaps_measure.py --pool <PumpSwap pool address> --minutes 15 --out swaps.json [--cafile CA.pem]

Needs the `websockets` package in a scratch environment (dev only; nothing in the desk imports this script).
Run it from DEV or a scratch folder, never the LIVE folder. Prints and saves counts, timings and % differences only.

What it does:
1. Reads the pool account (vault pairing, quote mint = wrapped SOL) and the token mint (decimals) once.
2. Subscribes (commitment confirmed) to logs mentioning the pool and to both vault accounts, feeding desk_swaps.SwapBook.
   Reconnects with backoff; a disconnection is a feed gap (missing, never no-trade).
3. Polls GeckoTerminal's newest 1m bars every 15 s, to time when each active minute first becomes visible there
   (interval between the last poll without it and the first with it, relative to the minute's close).
4. Afterwards, independently: getSignaturesForAddress(pool) for the window (misses / extras), a capped sample of
   getTransaction (vault balance changes vs. the decoded swaps), GeckoTerminal's confirmed 1m bars vs. our 1m roll-up,
   and vault notifications vs. reserves predicted from the swaps (unexplained changes = liquidity or fee movements).
RPC calls go through one RpcBudget (per-method and total caps per 10 s, far below the desk's SHADOW budget).
"""
import argparse
import asyncio
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import desk_swaps as ds  # noqa: E402

RPC_HTTP = "https://api.mainnet-beta.solana.com"
RPC_WS = "wss://api.mainnet-beta.solana.com"
GT = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{}/ohlcv/minute"
BUDGET = ds.RpcBudget({"getAccountInfo": 3, "getSignaturesForAddress": 3, "getTransaction": 4}, total=8)
CALLS = {"rpc": {}, "gt": 0, "gt_429": 0, "rpc_refused": 0}


def q(xs, p):
    xs = sorted(x for x in xs if x is not None)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 4) if xs else None


def http_json(url, ctx, body=None, headers=None):
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None,
                                 dict({"Content-Type": "application/json", "User-Agent": "desk-swaps-measure/1.0"},
                                      **(headers or {})))
    with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
        return json.loads(r.read())


async def rpc(method, params, ctx):
    """One budgeted RPC call. A 429 backs off (Retry-After if given, else 2 s doubling) and retries twice; then {}."""
    wait = 2.0
    for _ in range(3):
        while not BUDGET.take(method):
            CALLS["rpc_refused"] += 1
            await asyncio.sleep(1.5)
        CALLS["rpc"][method] = CALLS["rpc"].get(method, 0) + 1
        try:
            return await asyncio.to_thread(http_json, RPC_HTTP, ctx, {"jsonrpc": "2.0", "id": 1, "method": method,
                                                                      "params": params})
        except urllib.error.HTTPError as e:
            if e.code != 429:
                CALLS.setdefault("rpc_http_errors", []).append(e.code)
                return {}
            CALLS["rpc_429"] = CALLS.get("rpc_429", 0) + 1
            ra = e.headers.get("Retry-After")
            await asyncio.sleep(float(ra) if ra and ra.isdigit() and int(ra) > 0 else wait)
            wait *= 2
        except Exception as e:                                  # noqa: BLE001
            CALLS.setdefault("rpc_errors", []).append(type(e).__name__)
            return {}
    return {}


def gt_bars(pool, ctx, limit):
    CALLS["gt"] += 1
    url = GT.format(pool) + f"?aggregate=1&limit={limit}&currency=token"
    try:
        d = http_json(url, ctx, headers={"Accept": "application/json;version=20230302"})
    except urllib.error.HTTPError as e:
        if e.code == 429:
            CALLS["gt_429"] += 1
        return None
    rows = ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    return {int(r[0]): tuple(float(x) for x in r[1:6]) for r in rows}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", required=True)
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--settle", type=float, default=180, help="seconds to wait before fetching confirmed GT bars")
    ap.add_argument("--tx-samples", type=int, default=8)
    ap.add_argument("--cafile")
    ap.add_argument("--out")
    a = ap.parse_args()
    import websockets
    ctx = ssl.create_default_context(cafile=a.cafile) if a.cafile else ssl.create_default_context()
    out = dict(started_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), pool=a.pool[:6] + "…")

    # 1. pool account: vault pairing and quote mint; mint decimals
    acc = (await rpc("getAccountInfo", [a.pool, {"encoding": "base64", "commitment": "confirmed"}], ctx))["result"]["value"]
    raw = base64.b64decode(acc["data"][0])
    owner_ok = acc["owner"] == ds.PUMPSWAP
    base_mint, quote_mint = ds.b58(raw[43:75]), ds.b58(raw[75:107])
    vault_base, vault_quote = ds.b58(raw[139:171]), ds.b58(raw[171:203])
    mint = (await rpc("getAccountInfo", [base_mint, {"encoding": "jsonParsed", "commitment": "confirmed"}], ctx))
    dec = mint["result"]["value"]["data"]["parsed"]["info"]["decimals"]
    out.update(pool_owner_is_pumpswap=owner_ok, quote_is_wsol=quote_mint == ds.WSOL, base_decimals=dec)
    if not owner_ok or quote_mint != ds.WSOL:
        out["stopped"] = "not a PumpSwap SOL pool: unsupported"
        print(json.dumps(out, indent=1))
        return

    book = ds.SwapBook(a.pool, dec)
    vault_notes = []                       # (slot, which, amount, received)
    proc_ms, reserve_ms, net_s = [], [], []
    gt_polls = []                          # (poll time, set of bar opens) for first-visibility
    first_slot = last_slot = None
    seen_sigs, ok_sigs_seen = set(), set()
    reconnects, end = 0, time.time() + a.minutes * 60
    down_since = None

    async def poll_gt():
        while time.time() < end:
            bars = await asyncio.to_thread(gt_bars, a.pool, ctx, 3)
            if bars is not None:
                gt_polls.append((time.time(), bars))
            await asyncio.sleep(15)

    async def collect():
        nonlocal first_slot, last_slot, reconnects, down_since
        backoff = 1
        while time.time() < end:
            try:
                async with websockets.connect(RPC_WS, ssl=ctx, max_size=2 ** 24, open_timeout=20) as ws:
                    for i, (m, p) in enumerate([("logsSubscribe", [{"mentions": [a.pool]}, {"commitment": "confirmed"}]),
                                                ("accountSubscribe", [vault_base, {"encoding": "jsonParsed", "commitment": "confirmed"}]),
                                                ("accountSubscribe", [vault_quote, {"encoding": "jsonParsed", "commitment": "confirmed"}])]):
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": i + 1, "method": m, "params": p}))
                    subs = {}
                    now = time.time()
                    if down_since is not None:
                        book.feed_gap(int(down_since), int(now) + 1)
                        down_since = None
                    book.feed_up(int(now) + 2)       # first full second after subscribing
                    backoff = 1
                    while time.time() < end:
                        try:
                            msg = json.loads(await asyncio.wait_for(ws.recv(), max(0.1, end - time.time())))
                        except asyncio.TimeoutError:
                            break
                        t_rx = time.time()
                        p0 = time.perf_counter()
                        if "id" in msg and "result" in msg:
                            subs[msg["result"]] = msg["id"]
                            continue
                        par = msg.get("params") or {}
                        which = subs.get(par.get("subscription"))
                        res = par.get("result") or {}
                        slot = (res.get("context") or {}).get("slot")
                        if which == 1:
                            v = res["value"]
                            new = book.add_tx(slot, v["signature"], v.get("err"), v.get("logs"), received=t_rx)
                            seen_sigs.add((slot, v["signature"]))
                            if v.get("err") is None:
                                ok_sigs_seen.add((slot, v["signature"]))
                            for ev in new:
                                book.candles(1, ev["block_ts"], ev["block_ts"] + 1)
                                net_s.append(t_rx - ev["block_ts"])
                            if new:
                                proc_ms.append((time.perf_counter() - p0) * 1000)
                            first_slot = slot if first_slot is None else first_slot
                            last_slot = slot
                        elif which in (2, 3):
                            amt = int(res["value"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                            vault_notes.append((slot, "base" if which == 2 else "quote", amt, t_rx))
                            reserve_ms.append((time.perf_counter() - p0) * 1000)
            except Exception as e:                       # noqa: BLE001
                out.setdefault("ws_errors", []).append(type(e).__name__)
            if time.time() < end:
                reconnects += 1
                down_since = down_since or time.time()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    t_start = time.time()
    await asyncio.gather(collect(), poll_gt())
    t_end = time.time()
    swaps = list(book.swaps.values())
    out.update(minutes=round((t_end - t_start) / 60, 1), reconnects=reconnects, gaps=len(book.gaps),
               counts=dict(book.counts), slot_span=(last_slot - first_slot) if first_slot else 0)

    # timings
    out["local_ms_notification_to_1s_candle"] = dict(p50=q(proc_ms, .5), p95=q(proc_ms, .95), n=len(proc_ms))
    out["local_ms_vault_notification_to_reserve"] = dict(p50=q(reserve_ms, .5), p95=q(reserve_ms, .95), n=len(reserve_ms))
    out["network_s_receipt_minus_block_time"] = dict(p50=q(net_s, .5), p95=q(net_s, .95), n=len(net_s),
                                                     note="block time has 1 s resolution")

    # vault pairing / reserves: the slot's final swap (reserve chain) predicts that slot's final vault balances
    by_slot = {}
    for ev in swaps:
        by_slot.setdefault(ev["slot"], []).append(ev)
    rv = dict(checked=0, exact=0, off=0, ambiguous_chain=0, no_swap_in_slot=0)
    for slot, which, amt, _ in vault_notes:
        evs = by_slot.get(slot)
        if not evs:
            rv["no_swap_in_slot"] += 1
            continue
        ev = ds.final_in_slot(evs)
        if ev is None:
            rv["ambiguous_chain"] += 1
            continue
        pb, pq = ds.predicted_vaults(ev)
        rv["checked"] += 1
        diff = amt - (pb if which == "base" else pq)
        rv["exact" if diff == 0 else "off"] += 1
        rv[which + ("_exact" if diff == 0 else "_off")] = rv.get(which + ("_exact" if diff == 0 else "_off"), 0) + 1
        if diff and len(rv.setdefault("off_examples", [])) < 12:
            rv["off_examples"].append(dict(vault=which, diff=diff, side=ev["side"], lp_fee=ev["lp_fee"],
                                           protocol_fee=ev["protocol_fee"], creator_fee=ev.get("creator_fee"),
                                           swaps_in_slot=len(evs)))
    out["vault_vs_predicted_reserves"] = rv

    # GeckoTerminal visibility for minutes we saw trade in: first appearance, and when the bar stopped changing
    active = sorted({ev["block_ts"] // 60 * 60 for ev in swaps})
    appear, settle = [], []
    for m in active:
        seen = [(t, bars.get(m)) for t, bars in gt_polls]
        pres = [i for i, (t, v) in enumerate(seen) if v is not None]
        if not pres or pres[0] == 0:
            continue                                   # never seen, or already there at the first poll: no interval
        i0 = pres[0]
        appear.append((round(seen[i0 - 1][0] - (m + 60), 1), round(seen[i0][0] - (m + 60), 1)))
        last = seen[-1][1]
        j = max((i for i, (t, v) in enumerate(seen) if v != last), default=None)
        if last is not None and j is not None and j + 1 < len(seen) and j + 1 != len(seen) - 1:
            settle.append((round(seen[j][0] - (m + 60), 1), round(seen[j + 1][0] - (m + 60), 1)))
    out["gt_visibility_s_after_minute_close"] = dict(
        minutes_active=len(active), appear_n=len(appear), appear_first_present_p50=q([v[1] for v in appear], .5),
        appear_first_present_p95=q([v[1] for v in appear], .95), settle_n=len(settle),
        settle_first_stable_p50=q([v[1] for v in settle], .5), settle_first_stable_p95=q([v[1] for v in settle], .95),
        poll_every_s=15, appear_intervals=appear[:30], settle_intervals=settle[:30],
        note="interval = (last poll without / still changing, first poll with / stable); negative = before close")

    # independent signatures, compared only over the slots the fetched pages fully cover
    if first_slot:
        sigs, before, low, failed_page = {}, None, None, False
        for _ in range(8):
            prm = {"limit": 1000, "commitment": "confirmed"}
            if before:
                prm["before"] = before
            resp = await rpc("getSignaturesForAddress", [a.pool, prm], ctx)
            if "result" not in resp:
                failed_page = True
                break
            page = resp["result"] or []
            for s in page:
                sigs[s["signature"]] = (s["slot"], s.get("err") is None)
            if not page:
                break
            low = page[-1]["slot"]
            if low < first_slot:
                break
            before = page[-1]["signature"]
        lo = max(first_slot, low + 1) if low is not None else None
    if first_slot and lo is None:
        out["signatures_vs_independent"] = "UNAVAILABLE (first page failed)"
    elif first_slot:
        hi = last_slot
        ind = {s for s, (sl, ok) in sigs.items() if lo <= sl <= hi}
        ind_ok = {s for s in ind if sigs[s][1]}
        ours = {sig for sl, sig in seen_sigs if lo <= sl <= hi}
        ours_ok = {sig for sl, sig in ok_sigs_seen if lo <= sl <= hi}
        swap_sigs = {e["signature"] for e in book.swaps.values() if lo <= e["slot"] <= hi}
        out["signatures_vs_independent"] = dict(
            pages_incomplete=failed_page, slots_compared=hi - lo + 1, independent=len(ind), independent_ok=len(ind_ok), ours=len(ours),
            independent_not_ours=len(ind - ours), ours_not_independent=len(ours - ind),
            ok_independent_not_ours=len(ind_ok - ours_ok), swap_sigs=len(swap_sigs),
            swap_sigs_not_independent=len(swap_sigs - ind))

    # capped transaction samples: vault balance change vs. decoded swaps
    sample = sorted({k[0] for k in book.swaps})[:: max(1, len(book.swaps) // max(1, a.tx_samples))][:a.tx_samples]
    tx_ok = tx_bad = tx_base_ok = tx_quote_ok = 0
    for sig in sample:
        resp = await rpc("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                                  "maxSupportedTransactionVersion": 1}], ctx)
        r = resp.get("result")
        if not r:
            out.setdefault("tx_sample_errors", []).append((resp.get("error") or {}).get("message", "null result")[:80])
            continue
        keys = r["transaction"]["message"]["accountKeys"] + (r["meta"].get("loadedAddresses") or {}).get("writable", []) \
            + (r["meta"].get("loadedAddresses") or {}).get("readonly", [])
        def bal(lst, acct):
            for b in lst or []:
                if keys[b["accountIndex"]] == acct:
                    return int(b["uiTokenAmount"]["amount"])
        dq = (bal(r["meta"]["postTokenBalances"], vault_quote) or 0) - (bal(r["meta"]["preTokenBalances"], vault_quote) or 0)
        db = (bal(r["meta"]["postTokenBalances"], vault_base) or 0) - (bal(r["meta"]["preTokenBalances"], vault_base) or 0)
        eq = eb = 0
        for ev in (e for e in swaps if e["signature"] == sig):
            pb, pq = ds.predicted_vaults(ev)
            eb += pb - ev["pool_base_before"]
            eq += pq - ev["pool_quote_before"]
        tx_ok, tx_bad = (tx_ok + 1, tx_bad) if (eq == dq and eb == db) else (tx_ok, tx_bad + 1)
        tx_base_ok += eb == db
        tx_quote_ok += eq == dq
    out["tx_samples_vault_delta_match"] = dict(sampled=len(sample), match=tx_ok, mismatch=tx_bad,
                                               base_match=tx_base_ok, quote_match=tx_quote_ok)

    # confirmed GeckoTerminal 1m vs our roll-up
    await asyncio.sleep(a.settle)
    prov = await asyncio.to_thread(gt_bars, a.pool, ctx, 60) or {}
    s0 = int(t_start) // 60 * 60 + 60
    s1 = int(t_end) // 60 * 60
    ours = book.roll_minute(s0, s1)
    rec, cd, vd = ds.reconcile_minutes(ours, prov)
    out["gt_1m_vs_ours"] = dict(rec, close_diff_pct_p50=q(cd, .5), close_diff_pct_p95=q(cd, .95),
                                vol_diff_pct_p50=q(vd, .5), vol_diff_pct_p95=q(vd, .95), minutes=len(ours))
    out["calls"] = dict(CALLS, budget_refused=dict(BUDGET.refused))
    print(json.dumps(out, indent=1))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)


if __name__ == "__main__":
    asyncio.run(main())
