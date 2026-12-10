"""Phone view: a second server that can only SHOW things. The phone page, the full terminal page and the journal load;
every action (pause/reset a bot, save a key, run a data check or backup) is refused and changes nothing."""
import json, re, tempfile, threading, urllib.error, urllib.request
from pathlib import Path
import _setup
import terminal as T, strategy_vwap as S, phone
R = []
def check(name, cond, info=''):
    R.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name, info)
T.HERE = Path(tempfile.mkdtemp())                  # never the real data folder

b = T.PaperBot("bp", "Phone test", S, S.CONFIG, ("VWAP",), "phone_account.json", needs_futures=False)
T.BOTS.clear(); T.BOTS["bp"] = b
was_on = b.enabled

# The port choice is checked without probing any port: free_port is replaced by a recorder that answers 0, so the
# operating system assigns a free port (the test guard refuses connections to ports this process doesn't hold).
asked, real_free_port = [], T.free_port
T.free_port = lambda start=8765: asked.append(start) or 0
try:
    srv = T.start_phone_server(18765)
finally:
    T.free_port = real_free_port
port = srv.server_address[1]
check("phone server asks for the first free port after the terminal's own", asked == [max(phone.PORT, 18765 + 1)], asked)
check("phone server listens on this PC only (127.0.0.1), on a port outside the terminal's range",
      srv.server_address[0] == "127.0.0.1" and port > 0 and port not in range(8765, 8800), srv.server_address)
base = f"http://127.0.0.1:{port}"

def get(path, method="GET", body=None):
    req = urllib.request.Request(base + path, method=method, data=body)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, "", e.headers

st, page, hd = get("/")
check("/ = the phone page", st == 200 and "view only" in page and "Open trades" in page and hd["Content-Type"].startswith("text/html"), st)
check("...it has a Content-Length (keep-alive rule)", int(hd["Content-Length"]) > 1000)
check("...links to the full terminal and the journal", 'href="/terminal"' in page and 'href="/journal"' in page)
check("...only asks the read-only addresses", set(re.findall(r"getJSON\(['`](/api/\w+)", page)) <= phone.READ_ONLY_PATHS,
      re.findall(r"getJSON\(['`](/api/\w+)", page))
st, full, _ = get("/terminal")
check("/terminal = the full terminal page", st == 200 and full == T.PAGE)
st, _, _ = get("/journal")
check("/journal loads", st == 200)
st, body, _ = get("/api/bots?coin=BTC&bot=-")
d = json.loads(body) if st == 200 else {}
check("/api/bots answers with each bot's open trades", st == 200 and "bp" in d and d["bp"]["open"] == [] and "equity" in d["bp"], st)
st, body, _ = get("/api/coins")
check("/api/coins answers (prices for the coin chips)", st == 200 and isinstance(json.loads(body), list))
st, _, _ = get("/api/candles?coin=BTC&tf=15m&tail=10")
check("/api/candles answers (the chart)", st == 200)

# actions are refused and change nothing
asked_dc, asked_bk = T.DATACHECK["asked"], T.BACKUP["asked"]
for path in ("/api/datacheck/run", "/api/backup/run"):
    st, _, _ = get(path)
    check(f"GET {path} refused (would start work)", st == 404, st)
check("...nothing was started", T.DATACHECK["asked"] == asked_dc and T.BACKUP["asked"] == asked_bk)
for path in ("/api/bot/toggle?id=bp", "/api/bot/reset?id=bp", "/api/coinalyze-key"):
    st, _, _ = get(path, "POST", b'{"key":"x"}')
    check(f"POST {path} refused", st == 403, st)
check("...the bot wasn't paused or reset", b.enabled == was_on)
check("...no key file was written", not any(T.HERE.rglob("*key*")))
st, _, _ = get("/../coinalyze_key.txt")
check("anything else = not found", st == 404 and get("/data/x")[0] == 404, st)
check("read-only list has no action address", not any(w in p for p in phone.READ_ONLY_PATHS for w in ("run", "toggle", "reset", "key", "open?")))
check("every read-only address is one the terminal really serves", all(f'url.path == "{p}"' in Path(T.__file__).read_text(encoding="utf-8") for p in phone.READ_ONLY_PATHS))

# the main terminal (port 8765) keeps its buttons
check("the terminal's own server still has its buttons", T.Handler.do_POST is T._do_POST and T.PhoneHandler.do_POST is not T._do_POST)
srv.shutdown()
print(f"\n{sum(R)}/{len(R)} passed")
