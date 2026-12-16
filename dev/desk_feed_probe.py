"""desk_feed_probe.py - read-only check of the free candle sources the Memecoin Desk screen uses.

    python dev/desk_feed_probe.py                  # ~10 minutes, about 60 GeckoTerminal and 30 DEX Screener calls
    python dev/desk_feed_probe.py --rounds 1       # quicker (lag from one round only)
    python dev/desk_feed_probe.py --limits         # also measure the real per-minute limits (bursts until a 429)
    python dev/desk_feed_probe.py --out probe.json # also save the summary (counts, timings and % only)

Standard library only, no keys, no account, no RPC, no writes except the optional --out file. Run it from a DEV folder
(never the LIVE folder). It prints counts, timings and percentage differences only: no price series are saved.

What it measures, for up to 3 pools in each group (picked from GeckoTerminal's new and trending Solana pools):
  pre-graduation   pump.fun bonding-curve pools
  newly migrated   pools created in the last 48 h on another DEX (e.g. PumpSwap)
  established      pools older than 7 days with over $100k liquidity
- sample counts, coverage (bars present / minutes spanned), unknown gaps, provider-filled no-trade minutes,
  invalid and duplicate bars (GeckoTerminal 1m, 1000 bars, with and without include_empty_intervals)
- lag: seconds from the newest bar's close to when it was seen, over several rounds (median and p95)
- local 5m roll-ups from complete 1m windows vs GeckoTerminal's own 5m bars: matched count, close and volume differences
- volume units: currency=token vs currency=usd for the same pool (does "token" volume mean quote-token units?)
- DEX Screener price vs GeckoTerminal's newest close; whether the pool is quoted in SOL; the token's pools (migrations)
- calls made, 429s and Retry-After headers seen; with --limits, the first 429 in a burst for each source
"""
import argparse
import calendar
import json
import statistics
import sys
import time
import urllib.error
import urllib.request

GT = "https://api.geckoterminal.com/api/v2"
DS = "https://api.dexscreener.com"
WSOL = "So11111111111111111111111111111111111111112"
UA = {"User-Agent": "trading-desk-probe/1.0"}
LOG = dict(gt_calls=0, ds_calls=0, http_429=0, retry_after_seen=[], errors=0)


def get(api, url, pause=True):
    """One GET. GeckoTerminal calls are spaced 10 s apart (6 a minute) unless pause=False (limit test)."""
    if api == "gt" and pause:
        wait = 10 - (time.time() - get.last_gt)
        if wait > 0:
            time.sleep(wait)
        get.last_gt = time.time()
    LOG[api + "_calls"] += 1
    hdr = dict(UA, Accept="application/json;version=20230302" if api == "gt" else "application/json")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=15) as r:
            return json.loads(r.read().decode("utf-8")), 200, None
    except urllib.error.HTTPError as e:
        if e.code == 429:
            LOG["http_429"] += 1
            ra = e.headers.get("Retry-After")
            if ra:
                LOG["retry_after_seen"].append(ra)
            return None, 429, ra
        LOG["errors"] += 1
        return None, e.code, None
    except Exception:                                   # noqa: BLE001
        LOG["errors"] += 1
        return None, 0, None


get.last_gt = 0.0


def pct(a, b):
    return abs(a / b - 1) * 100 if b else None


def q(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return round(xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))], 4)


def ohlcv(pool, agg, limit, currency="usd", empty=False):
    d, code, _ = get("gt", f"{GT}/networks/solana/pools/{pool}/ohlcv/minute?aggregate={agg}&limit={limit}&currency={currency}"
                           f"&token=base&include_empty_intervals={'true' if empty else 'false'}")
    rows = ((d or {}).get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    return rows, code


def clean(rows, sec, now):
    good, bad, dup = {}, 0, 0
    for r in rows:
        try:
            t, o, h, lo, c, v = (float(x) for x in r[:6])
        except (TypeError, ValueError):
            bad += 1
            continue
        t = int(t)
        if t % sec or t > now or min(o, h, lo, c) <= 0 or v < 0 or h < max(o, c, lo) or lo > min(o, c, h):
            bad += 1
            continue
        if t in good:
            dup += 1
        good[t] = (t, o, h, lo, c, v)
    return [good[t] for t in sorted(good)], bad, dup


def pick_pools(per_group):
    now = time.time()
    found = {"pre-graduation": [], "newly migrated": [], "established": []}
    for path in ("new_pools", "trending_pools", "pools"):
        d, code, _ = get("gt", f"{GT}/networks/solana/{path}?include=dex,base_token&page=1")
        for p in (d or {}).get("data") or []:
            a, rel = p.get("attributes") or {}, p.get("relationships") or {}
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
            mint = str(((rel.get("base_token") or {}).get("data") or {}).get("id", "")).split("_", 1)[-1]
            created = a.get("pool_created_at")
            try:
                age_h = (now - calendar.timegm(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S"))) / 3600
            except (TypeError, ValueError):
                age_h = None
            liq = float(a.get("reserve_in_usd") or 0)
            g = ("pre-graduation" if "pump" in dex and "swap" not in dex else
                 "newly migrated" if age_h is not None and age_h <= 48 else
                 "established" if age_h is not None and age_h >= 168 and liq >= 100_000 else None)
            if g and len(found[g]) < per_group and all(x["pool"] != a.get("address") for x in found[g]):
                found[g].append(dict(pool=a.get("address"), mint=mint, dex=dex, age_h=round(age_h or 0, 1), liq_usd=round(liq)))
        if all(len(v) >= per_group for v in found.values()):
            break
    return found


def probe_pool(p, rounds):
    now = time.time()
    out = dict(dex=p["dex"], age_h=p["age_h"], liq_usd=p["liq_usd"])
    raw, code = ohlcv(p["pool"], 1, 1000)
    bars, bad, dup = clean(raw, 60, now)
    out.update(http=code, samples=len(bars), invalid=bad, duplicates=dup)
    if bars:
        span = (bars[-1][0] - bars[0][0]) // 60 + 1
        gaps = sum(1 for a, b in zip(bars, bars[1:]) if b[0] - a[0] > 60)
        out.update(minutes_spanned=span, coverage_pct=round(len(bars) / span * 100, 1), gap_runs=gaps,
                   missing_minutes=span - len(bars))
    raw_e, _ = ohlcv(p["pool"], 1, 1000, empty=True)
    be, _, _ = clean(raw_e, 60, now)
    if be:
        flat = sum(1 for b in be if b[5] == 0 and b[1] == b[2] == b[3] == b[4])
        span_e = (be[-1][0] - be[0][0]) // 60 + 1
        out.update(with_empty_samples=len(be), no_trade_minutes=flat, with_empty_coverage_pct=round(len(be) / span_e * 100, 1))
    # local 5m roll-ups vs provider 5m (complete windows of closed 1m bars only)
    raw5, _ = ohlcv(p["pool"], 5, 200, empty=True)
    b5, _, _ = clean(raw5, 300, now)
    src = be or bars
    win = {}
    for b in src:
        if b[0] + 60 + 120 <= now:
            win.setdefault(b[0] // 300 * 300, []).append(b)
    prov = {b[0]: b for b in b5 if b[0] + 300 + 120 <= now}
    dc, dv = [], []
    for t, bs in win.items():
        if len(bs) == 5 and t in prov:
            dc.append(pct(bs[-1][4], prov[t][4]))
            vv = sum(b[5] for b in bs)
            if prov[t][5] or vv:
                dv.append(abs(vv - prov[t][5]) / max(prov[t][5], vv) * 100)
    out.update(rollup_matched=len(dc), rollup_close_diff_pct_median=q(dc, .5), rollup_close_diff_pct_p95=q(dc, .95),
               rollup_volume_diff_pct_median=q(dv, .5), rollup_volume_diff_pct_p95=q(dv, .95))
    # volume units: currency=token vs usd
    ru, _ = ohlcv(p["pool"], 1, 60, "usd")
    rt, _ = ohlcv(p["pool"], 1, 60, "token")
    bu, _, _ = clean(ru, 60, now)
    bt, _, _ = clean(rt, 60, now)
    tu, tt = {b[0]: b for b in bu}, {b[0]: b for b in bt}
    pr, vr = [], []
    for t in set(tu) & set(tt):
        if tt[t][4] and tt[t][5]:
            pr.append(tu[t][4] / tt[t][4])
            vr.append(tu[t][5] / tt[t][5])
    if pr:
        mp, mv = statistics.median(pr), statistics.median(vr)
        out.update(usd_per_quote_from_price=round(mp, 6), usd_volume_over_token_volume=round(mv, 6),
                   token_volume_unit=("quote token" if abs(mv / mp - 1) < 0.05 else "USD" if abs(mv - 1) < 0.05 else "unclear"))
    # DEX Screener: price, quote token, the token's pools
    d, code, _ = get("ds", f"{DS}/latest/dex/pairs/solana/{p['pool']}")
    pair = ((d or {}).get("pairs") or [None])[0] or (d or {}).get("pair")
    if pair and bars:
        out.update(ds_quote_is_sol=((pair.get("quoteToken") or {}).get("address") == WSOL), ds_dex=pair.get("dexId"),
                   ds_vs_gt_last_close_pct=round(pct(float(pair.get("priceUsd") or 0) or bars[-1][4], bars[-1][4]) or 0, 3))
    d, code, _ = get("ds", f"{DS}/token-pairs/v1/solana/{p['mint']}")
    if isinstance(d, list):
        ps = [x for x in d if (x.get("baseToken") or {}).get("address") == p["mint"]]
        best = max(ps, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0)) if ps else None
        out.update(token_pools=len(ps), most_liquid_is_this_pool=bool(best and best.get("pairAddress") == p["pool"]),
                   most_liquid_dex=best.get("dexId") if best else None)
    # lag over rounds
    lags = []
    for r in range(rounds):
        if r:
            time.sleep(70)
        rr, _ = ohlcv(p["pool"], 1, 5)
        br, _, _ = clean(rr, 60, time.time())
        if br:
            closed = [b for b in br if b[0] + 60 <= time.time()]
            if closed:
                lags.append(time.time() - (closed[-1][0] + 60))
    out.update(lag_samples=len(lags), lag_s_median=q(lags, .5), lag_s_p95=q(lags, .95))
    return out


def limits():
    """Burst each source until the first 429 (GeckoTerminal at most 40 calls, DEX Screener at most 80)."""
    res = {}
    for api, url, cap in (("gt", f"{GT}/networks/solana/trending_pools?page=1", 40),
                          ("ds", f"{DS}/latest/dex/pairs/solana/{WSOL}", 80)):
        t0, first, ra = time.time(), None, None
        for i in range(cap):
            _, code, retry = get(api, url, pause=False)
            if code == 429:
                first, ra = i + 1, retry
                break
        res[api] = dict(calls_before_429=(first - 1) if first else cap, hit_429=bool(first), seconds=round(time.time() - t0, 1),
                        retry_after=ra)
        time.sleep(65)                               # let the window reset before anything else
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--per-group", type=int, default=3)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--limits", action="store_true")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    t0 = time.time()
    summary = dict(started_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), groups={})
    if a.limits:
        summary["limits"] = limits()
    for g, pools in pick_pools(a.per_group).items():
        summary["groups"][g] = [probe_pool(p, a.rounds) for p in pools]
        if not pools:
            summary["groups"][g] = "none found in this sample (unsupported or not trending right now)"
    allp = [x for v in summary["groups"].values() if isinstance(v, list) for x in v]
    lag = [x["lag_s_median"] for x in allp if x.get("lag_s_median") is not None]
    summary["overall"] = dict(pools=len(allp), coverage_pct_median=q([x.get("coverage_pct") for x in allp], .5),
                              lag_s_median=q(lag, .5), lag_s_p95=q([x.get("lag_s_p95") for x in allp], .95),
                              token_volume_units=sorted({x.get("token_volume_unit") for x in allp if x.get("token_volume_unit")}),
                              minutes=round((time.time() - t0) / 60, 1), **{k: v for k, v in LOG.items()})
    text = json.dumps(summary, indent=1)
    print(text)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
