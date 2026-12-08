"""The bot dashboard (/journal): Project's copies matched to Project trade by trade, how trades ended, the signal
tally, settings versions, the "too early to judge" verdict, the coin filter, and the account file that no longer
forgets trades after 500 (older ones go to an archive file and are read back on start)."""
import http.client, json, tempfile, threading, time; from pathlib import Path; import _setup
import journal as J, strategy as S
import terminal as T
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
M1, H = 60_000, 3_600_000
T0 = 1_796_000_000_000

def tr(coin, side, t, r, why="target", hold=H, **kw):
    x = dict(coin=coin, setup="REVERSAL", side=side, entry_time=t, signal_time=t, entry=100.0, stop=99.0, target=102.0,
             qty=1.0, risk_usd=100.0, exit_time=t + hold, exit=101.0, why=why, r=r, pnl=r * 100.0, fees=1.0)
    x.update(kw)
    return x

# ---------- same trade, side by side ----------
ctl = [tr("BTC", "long", T0, -1.0, "stop"), tr("ETH", "short", T0 + 2 * H, 1.5), tr("BTC", "long", T0 + 5 * H, 2.0)]
cpy = [tr("BTC", "long", T0 + 5 * M1, 0.0, "stop", stop=100.1, orig_stop=99.0, mgmt=[dict(t=T0, what="be")]),
       tr("BTC", "long", T0 + 5 * H, 2.0), tr("SOL", "long", T0 + 9 * H, 1.0)]
p = J.pair_trades(ctl, cpy)
s = p["summary"]
check("pairing: a copy's trade within 15 min of Project's (same coin + side) is 'the same trade'", s["both"]["n"] == 2, s["both"])
check("pairing: a trade only Project took is listed as skipped by the copy", s["control_only"]["n"] == 1 and p["control_only"][0]["t"]["coin"] == "ETH")
check("pairing: a trade only the copy took is listed as extra", s["other_only"]["n"] == 1 and p["other_only"][0]["t"]["coin"] == "SOL")
check("pairing: difference per shared trade = copy R - Project R (breakeven saved 1R on one, same on the other)",
      abs(s["both"]["diff"]["avg"] - 0.5) < 1e-9 and s["both"]["better"] == 1 and s["both"]["same"] == 1, s["both"]["diff"]["avg"])
check("pairing: what Project made on the trades the copy skipped", s["control_only"]["total_r"] == 1.5 and s["control_only"]["winners"] == 1)
check("pairing: a different coin or direction never pairs", J.pair_trades([tr("BTC", "long", T0, 1)], [tr("BTC", "short", T0, 1)])["summary"]["both"]["n"] == 0)
check("pairing: more than 15 min apart doesn't pair", J.pair_trades([tr("BTC", "long", T0, 1)], [tr("BTC", "long", T0 + 20 * M1, 1)])["summary"]["both"]["n"] == 0)
full = [tr(c, "long", T0, 0.5, hold=10 * H) for c in ("BTC", "ETH", "ZEC", "BTC")]
full[3]["side"] = "short"
q = J.pair_trades(full, [tr("SOL", "long", T0 + H, 1.0)], max_open=4)
check("pairing: an extra trade taken while Project was full (4 open) says so", "maximum trades open" in q["other_only"][0]["why"], q["other_only"][0]["why"])
q = J.pair_trades([tr("SOL", "long", T0 + H, 1.0)], full, max_open=4)
check("pairing: a Project trade the copy missed because it was full says so", "maximum trades open" in q["control_only"][0]["why"])
opn = dict(tr("BTC", "long", T0, 0), r=None, pnl=None); [opn.pop(k) for k in ("exit_time", "exit", "why")]
q = J.pair_trades([tr("BTC", "long", T0, 1.0)], [opn])
check("pairing: an open copy trade still pairs, but only closed pairs count in the numbers", q["summary"]["both"]["n"] == 1 and q["summary"]["both"]["closed"] == 0)
sb = J.side_by_side(ctl, cpy)
check("side-by-side rows carry what the page needs (ids, R, how it ended)", sb["both"][0]["o"]["id"] and {r["c"]["exit"] for r in sb["both"]} >= {"target"}
      and any(r["o"]["exit"] == "moved stop" for r in sb["both"]))

# ---------- how trades ended ----------
ks = [J.exit_kind(x) for x in cpy] + [J.exit_kind(tr("BTC", "long", T0, -1, "stop")), J.exit_kind(tr("BTC", "long", T0, .2, "managed exit")),
                                       J.exit_kind(tr("BTC", "long", T0, .1, "time"))]
check("exit kinds: a stop the bot had moved is told apart from the planned stop", ks == ["moved stop", "target", "target", "stop", "managed exit", "time"], ks)
et = J.exit_table(ctl + cpy)
check("exit table: shares add up to 100% and counts to the trade total", abs(sum(r["share"] for r in et) - 100) < 1e-9 and sum(r["trades"] for r in et) == 6)
check("exit table: average R per way of ending", next(r for r in et if r["kind"] == "target")["avg_r"] == (1.5 + 2 + 2 + 1) / 4)

# ---------- verdicts ----------
c = J.confidence([1.0, -1.0] * 5)
check("verdict: under 30 trades -> too early to judge", c["level"] == "early" and "too early" in c["label"], c["label"])
c = J.confidence([1.5, -1.0, 2.0, 0.8] * 10)
check("verdict: 40 clearly profitable trades -> making money beyond luck", c["level"] == "good" and c["lo"] > 0, c)
c = J.confidence([1.0, -1.0] * 20)
check("verdict: 40 trades that net out at zero -> can't tell from break-even", c["level"] == "unclear" and c["lo"] < 0 < c["hi"])
check("verdict: no trades", J.confidence([])["level"] == "none")
st = J.summarize([tr("BTC", "long", T0, 1.0), tr("BTC", "long", T0 + H, -2.0), tr("BTC", "long", T0 + 2 * H, 0.5)], 10_000)
check("summary: return, win rate, drawdown from the peak", abs(st["return_pct"] + 0.5) < 1e-9 and abs(st["win_rate"] - 200 / 3) < 1e-9
      and abs(st["max_drawdown_pct"] - 200 / 10100 * 100) < 1e-9, st)

# ---------- signal reasons, grouped ----------
texts = {"already 4 trades open (max 4 across all coins)": "max_open", "already in a BTC reversal long": "same",
         "cooldown - a BTC reversal long closed less than 30 min ago": "cooldown",
         "account exposure cap reached (10x equity across all coins)": "exposure",
         "reward:risk fell below 1.5 at the fill price (after slippage and fees)": "rr",
         "price had already moved past the stop or target by the time it could fill": "moved", "no live price": "no_price", "???": "other"}
got = {t: J.skip_kind(t) for t in texts}
check("skip reasons from the terminal and the account map to the right group", got == texts, {t: g for t, g in got.items() if texts[t] != g})
src = (_setup.ROOT / "terminal.py").read_text()
check("the grouped reasons match the words the terminal actually uses", all(w in src or w in (_setup.ROOT / "strategy.py").read_text()
      for w in ("trades open (max", "already in a", "cooldown", "exposure cap", "reward:risk", "already moved past", "no live price")))

# ---------- settings versions ----------
f1 = J.rules_fingerprint(dict(S.CONFIG)); f2 = J.rules_fingerprint(dict(S.CONFIG, risk_pct=S.CONFIG["risk_pct"] + 0.1))
check("settings code: same settings -> same code, any change -> new code", f1 == J.rules_fingerprint(dict(S.CONFIG)) and f1 != f2 and len(f1) == 6)
vt = J.version_table([tr("BTC", "long", T0, 1, rules_ver="aaa111"), tr("BTC", "long", T0, -1, rules_ver="bbb222"), tr("BTC", "long", T0, 2)],
                     {"aaa111": T0, "bbb222": T0 + H}, "bbb222")
check("versions table: newest first, current marked, untracked old trades grouped", [v["ver"] for v in vt] == ["bbb222", "aaa111", None]
      and vt[0]["current"] and vt[2]["trades"] == 1, vt)

# ---------- the whole dashboard, with the coin filter ----------
bots = [dict(key="b3", name="Project", start=10_000, equity=10_000, closed=ctl, open=[], cfg=S.CONFIG, events=[dict(t=T0, coin="ETH", text="x")]),
        dict(key="b5", name="Project + Breakeven", start=10_000, equity=10_000, closed=cpy, open=[], cfg=S.CONFIG, control="b3",
             funnel=dict(since=T0, coins={"BTC": dict(found=5, taken=2, missed=1, skips={"max_open": 3}), "SOL": dict(found=1, taken=1, skips={})}),
             versions={"abc123": T0}, rules_ver="abc123")]
d = J.dashboard(bots)
b5 = d["bots"][1]
check("dashboard: copies get a side-by-side against their control, Project doesn't", "vs" in b5 and "vs" not in d["bots"][0])
check("dashboard: signal tally adds up across coins, reasons listed", b5["funnel"]["found"] == 6 and b5["funnel"]["taken"] == 3
      and b5["funnel"]["skip_rows"][0]["n"] == 3 and b5["funnel"]["missed"] == 1)
check("dashboard: P&L chart starts at $0 and ends at the total", b5["pnl_curve"][0][1] == 0 and b5["pnl_curve"][-1][1] == round(sum(x["pnl"] for x in cpy), 2))
e = J.dashboard(bots, coin="BTC")
check("coin filter: only that coin's trades, numbers and signals", all(x["coin"] == "BTC" for b in e["bots"] for x in b["trades"])
      and e["bots"][0]["stats"]["trades"] == 2 and e["bots"][1]["funnel"]["found"] == 5 and e["bots"][0]["events"] == [])
check("coin filter: side by side only compares that coin", e["bots"][1]["vs"]["summary"]["other_only"]["n"] == 0)
check("dashboard output is valid strict JSON for the browser", json.loads(T.safe_json(d)))

# ---------- the account file keeps every trade (archive past 500) ----------
tmp = Path(tempfile.mkdtemp())
T.HERE = tmp                                       # never the real data folder
b = T.PaperBot("bx", "Test", S, S.CONFIG, ("REVERSAL",), "test_account.json", needs_futures=False)
b.book.closed = [tr("BTC", "long", T0 + k * H, 0.1 * (k % 3 - 1)) for k in range(1200)]
b.save()
saved = json.loads(b.FILE.read_text())
check("archive: account file keeps the newest 500, the older 700 go to the archive", len(saved["closed"]) == 500 and saved["archived"] == 700
      and len(b.ARCHIVE.read_text().splitlines()) == 700)
b2 = T.PaperBot("bx", "Test", S, S.CONFIG, ("REVERSAL",), "test_account.json", needs_futures=False)
check("archive: on restart all 1200 trades are back, in order", len(b2.book.closed) == 1200 and b2.book.closed[0]["entry_time"] == T0
      and b2.book.closed[-1]["entry_time"] == T0 + 1199 * H)
b2.book.closed += [tr("BTC", "long", T0 + (1200 + k) * H, 1.0) for k in range(10)]
b2.save()
check("archive: new trades push only the overflow into the archive", len(b2.ARCHIVE.read_text().splitlines()) == 710)
with open(b2.ARCHIVE, "a") as fh:                  # a crash right after writing the archive, before the account file
    fh.write(json.dumps(tr("BTC", "long", T0, 9.9)) + "\n")
b3 = T.PaperBot("bx", "Test", S, S.CONFIG, ("REVERSAL",), "test_account.json", needs_futures=False)
check("archive: a half-finished save never duplicates trades", len(b3.book.closed) == 1210 and all(x["r"] != 9.9 for x in b3.book.closed))
check("settings version recorded for the bot", b3.rules_ver in b3.versions)
b3.count("BTC", "found"); b3.count("BTC", "skip", "max_open"); b3.save()
b4 = T.PaperBot("bx", "Test", S, S.CONFIG, ("REVERSAL",), "test_account.json", needs_futures=False)
check("signal tally survives a restart", b4.funnel["coins"]["BTC"]["found"] == 1 and b4.funnel["coins"]["BTC"]["skips"]["max_open"] == 1)
b4.reset()
check("reset: fresh account, old archive kept aside (renamed, not deleted)", b4.book.closed == [] and not b4.ARCHIVE.exists()
      and any("_reset_" in f.name for f in b4.FILE.parent.iterdir()) and b4.funnel["coins"] == {})
check("each new trade is stamped with the settings version", 'pos["rules_ver"] = self.rules_ver' in src)

# ---------- the page and its data over HTTP ----------
T.BOTS.clear(); T.BOTS.update(T.make_bots())
T.BOTS["b3"].book.closed = [dict(x, equity_after=10_000) for x in ctl]
T.BOTS["b5"].book.closed = [dict(x, equity_after=10_000) for x in cpy]
srv = T.ThreadingHTTPServer(("127.0.0.1", 0), T.Handler); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
def get(path):
    conn.request("GET", path); r = conn.getresponse(); return r, r.read()
t = time.time(); r, body = get("/api/journal"); ms = (time.time() - t) * 1000
d = json.loads(body)
check("/api/journal: all 8 bots, the 6 copies compared against Project", len(d["bots"]) == 8 and sorted(b["key"] for b in d["bots"] if b.get("vs")) == ["b4", "b5", "b6", "b7", "b8", "b9"])
check("/api/journal: copies show their own tuning numbers on the Rules tab", any(s["own"] for s in next(b for b in d["bots"] if b["key"] == "b5")["settings"])
      and not any(s["own"] for s in next(b for b in d["bots"] if b["key"] == "b3")["settings"]))
check("/api/journal: Breakeven vs Project shows the shared trades", next(b for b in d["bots"] if b["key"] == "b5")["vs"]["summary"]["both"]["n"] == 2)
check("/api/journal: quick to answer", ms < 1500, f"{ms:.0f} ms")
r, body = get("/api/journal?coin=ETH")
check("/api/journal?coin=ETH: only ETH", json.loads(body)["coin"] == "ETH" and all(x["coin"] == "ETH" for b in json.loads(body)["bots"] for x in b["trades"]))
r, body = get("/journal")
page = body.decode()
check("page: has every tab (Overview, Side by side, How trades ended, Signals, Rules, Bot detail, Trades)",
      all(w in page for w in ("'Overview'", "'Side by side'", "'How trades ended'", "'Signals'", "'Rules'", "'Bot detail'", "'Trades'")))
check("page: keeps the simple P&L chart, with bots that can be hidden", "Profit & loss" in page and "dashHidden" in page)
print(f"\n{sum(R)}/{len(R)} passed")
