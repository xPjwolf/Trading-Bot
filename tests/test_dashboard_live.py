"""Dashboard: open trades count at their live value (it no longer looks frozen between closed trades), and setups the bots
did NOT take are kept apart from real trades everywhere (their own summary, list and Patterns report)."""
import _setup
import journal as J
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
H = 3_600_000
T0 = 1_796_000_000_000
def tr(coin, t, r, **kw):
    x = dict(coin=coin, setup="REVERSAL", side="long", entry_time=t, signal_time=t, entry=100.0, stop=99.0, target=102.0,
             qty=1.0, risk_usd=100.0, exit_time=t + H, exit=101.0, why="target", r=r, pnl=r * 100.0, fees=1.0)
    x.update(kw); return x
def sh(coin, t, r, kind="max_open", **kw):
    x = dict(coin=coin, setup="REVERSAL", side="long", time=t, start=t, entry=100.0, stop=99.0, target=102.0,
             skip="4 trades open (max 4)", skip_kind=kind, result="target" if r > 0 else "stop", r=r, exit_time=t + H, features={"a": 1})
    x.update(kw); return x
closed = [tr("BTC", T0, 1.0), tr("ETH", T0 + 2 * H, -1.0)]
opened = [dict(coin="BTC", setup="REVERSAL", side="long", entry_time=T0 + 5 * H, entry=100.0, stop=99.0, target=102.0, qty=1.0,
               risk_usd=100.0, fees=1.0, unrealized=55.0, unrealized_r=0.55, price=100.6),
          dict(coin="SOL", setup="REVERSAL", side="long", entry_time=T0 + 6 * H, entry=100.0, stop=99.0, target=102.0, qty=1.0,
               risk_usd=100.0, fees=1.0, unrealized=-20.0, unrealized_r=-0.2, price=99.8)]
shadows = [sh("BTC", T0 + H, 1.5), sh("BTC", T0 + 3 * H, -1.0, kind="cooldown"), sh("ETH", T0 + 4 * H, -1.0),
           sh("BTC", T0 + 4 * H, 2.0, kind="taken"), dict(sh("BTC", T0 + 7 * H, 0), r=None)]
now = T0 + 8 * H
bot = dict(key="b3", name="Project", strat="", start=10_000, equity=10_000.0, closed=closed, open=opened, cfg={}, events=[],
           shadows=shadows, shadows_open=[])
d = J.dashboard([bot], now=now)["bots"][0]
check("open P&L: sum of the open trades' live value", d["open_pnl"] == 35.0 and abs(d["open_r"] - 0.35) < 1e-9, (d["open_pnl"], d["open_r"]))
check("equity counting open trades", d["equity_live"] == 10_035.0, d["equity_live"])
check("P&L chart: last point is now = closed P&L + open P&L (so it doesn't stop at the last closed trade)",
      d["pnl_curve"][-1] == [now, 35.0] and d["curve_live"], d["pnl_curve"][-1])
check("closed P&L stays closed-only", d["stats"]["pnl"] == 0.0 and d["stats"]["trades"] == 2)
d_btc = J.dashboard([bot], coin="BTC", now=now)["bots"][0]
check("coin filter: open P&L of that coin only", d_btc["open_pnl"] == 55.0, d_btc["open_pnl"])
k = d["skipped"]
check("skipped: only finished setups it did NOT take (the plainly-followed taken ones and unfinished ones left out)", k["stats"]["n"] == 3, k["stats"])
check("skipped: would-have totals", k["stats"]["total_r"] == -0.5 and k["stats"]["wins"] == 1)
check("skipped: grouped by reason, in plain words", {g["label"]: g["n"] for g in k["reasons"]} ==
      {"Account full (max trades open)": 2, "Cooldown after a recent trade": 1}, k["reasons"])
check("skipped: list newest first", [x["time"] for x in k["rows"]] == [T0 + 4 * H, T0 + 3 * H, T0 + H])
check("patterns: taken report holds real trades only", d["patterns_taken"]["shadow"] == 0)
check("patterns: skipped report holds skipped setups only", d["patterns_skipped"]["real"] == 0 and d["patterns_skipped"]["n"] == 3, d["patterns_skipped"]["n"])
check("no combined Patterns report any more", "patterns" not in d)
unk = dict(bot, open=[{k: v for k, v in opened[0].items() if k not in ("unrealized", "unrealized_r")}])
du = J.dashboard([unk], now=now)["bots"][0]
check("open trade without a live price: chart isn't given a made-up point", not du["curve_live"] and du["open_known"] is False)
page = J.JOURNAL_PAGE
check("page: tabs grouped into trades taken / not taken / learning", "'Trades taken'" in page and "'Not taken'" in page and "'Skipped setups'" in page)
check("page: says when it last updated, and keeps the last data if the terminal can't be reached", "Updated ${clock(lastOk)}" in page and "showing data from" in page)
print(f"\n{sum(R)}/{len(R)} passed")
raise SystemExit(0 if all(R) else 1)
