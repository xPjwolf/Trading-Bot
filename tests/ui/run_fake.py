"""
FAKE WORLD for testing the terminal without real exchanges: 4 fake spot exchanges (BTC/ETH/SOL/ZEC, Kraken with its
real ~1 request/s limit) and a fake Coinalyze with perps for every coin. Nothing touches the internet.

SAFE: it copies the code into a throwaway folder and runs there, so your real data/ folder is never touched.

    python tests/ui/run_fake.py                 # terminal at http://localhost:8765 (fake Coinalyze on :8899)
    python tests/ui/run_fake.py --slow-sol      # SOL's history arrives ~70s late (first-run download)
    python tests/ui/run_fake.py --coinbase-limit  # fake Coinbase refuses >10 requests/s, like the real one
"""
import _ui_blocked  # noqa: F401,E402,I001  (UI tests switched off until PR B3; must stay the first statement)
import sys, math, random, time, shutil, tempfile, os, collections, threading
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
SANDBOX = Path(os.environ.get("FAKE_SANDBOX") or Path(tempfile.gettempdir()) / "trading_fake_world")
FLAGS = set(a for a in sys.argv[1:] if a.startswith("--"))
SANDBOX.mkdir(parents=True, exist_ok=True)
for f in ROOT.glob("*.py"):
    shutil.copy2(f, SANDBOX / f.name)                      # code only - never the real data or key
(SANDBOX / "coinalyze_key.txt").write_text("good-key")   # the only key the fake Coinalyze accepts (not a real key)
os.chdir(SANDBOX)
sys.path.insert(0, str(SANDBOX))
sys.path.insert(1, str(Path(__file__).resolve().parent))
if "--slow-sol" in FLAGS:                                   # make it a first-run SOL download
    for f in (SANDBOX / "data").glob("coinbase_SOL-USD_*"):
        f.unlink()
os.environ.setdefault("DC_FIRST", "25")                    # data check runs 25s after start (instead of 3 min)
os.environ.setdefault("BACKUP_FIRST", "40")                # first backup 40s after start (instead of 10 min)
os.environ["BACKUP_CLOUD_DIR"] = str(SANDBOX / "fake_onedrive")   # never the real OneDrive
print(f"fake world running from {SANDBOX}")
import ccxt, terminal as T, record_orderbook as rob
BASE = {'BTC/USD': 90000.0, 'ETH/USD': 3100.0, 'SOL/USD': 145.0, 'ZEC/USD': 520.0}
PHASE = {'BTC/USD': 0, 'ETH/USD': 1.3, 'SOL/USD': 2.1, 'ZEC/USD': 3.7}
def mid_at(sym, ms):
    s = ms / 1000; b = BASE[sym]; ph = PHASE[sym]
    return b * (1 + 0.028 * math.sin(s / (3 * 86400) + ph) + 0.0034 * math.sin(s / 1500 + ph) + 0.0012 * math.sin(s / 260 + 2 * ph))
class Fake(ccxt.coinbase):
    def load_markets(self, *a, **k): return self.markets
    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=300, params={}):
        tf = self.parse_timeframe(timeframe) * 1000; now = self.milliseconds(); b = BASE[symbol]
        if since is None: since = now - (limit - 1) * tf
        t = since - since % tf + (tf if since % tf else 0); out = []
        while t <= now and len(out) < min(limit, 300):
            o = mid_at(symbol, t); c = mid_at(symbol, t + tf - 1)
            w = b * 0.0004
            out.append([t, o, max(o, c) + random.uniform(0.1, 1) * w, min(o, c) - random.uniform(0.1, 1) * w, c, random.uniform(20, 400) * 90000 / b]); t += tf
        return out
NAMES = {'coinbase': 'Coinbase Advanced', 'kraken': 'Kraken', 'bitstamp': 'Bitstamp', 'gemini': 'Gemini'}
LISTS = {'coinbase': ['BTC/USD', 'ETH/USD', 'SOL/USD', 'ZEC/USD'], 'kraken': ['BTC/USD', 'ETH/USD', 'SOL/USD', 'ZEC/USD'],
         'bitstamp': ['BTC/USD', 'ETH/USD', 'SOL/USD'], 'gemini': ['BTC/USD', 'ETH/USD', 'SOL/USD', 'ZEC/USD']}
def make_fake(name):
    f = Fake(); f.id = name; f.name = NAMES.get(name, name); f.markets = {s: {} for s in LISTS.get(name, ['BTC/USD'])}
    f.rateLimit = 1000 if name == 'kraken' else 100
    def fob(symbol, limit=None, params={}, _f=f):
        if limit and limit > 1000: raise ccxt.BadRequest('deep')
        b = BASE[symbol]; mid = mid_at(symbol, _f.milliseconds()); step = b * 0.0000189
        size = 90000 / b
        bids = [[mid - step / 2 - i * step, random.expovariate(6) * size] for i in range(1000)]
        asks = [[mid + step / 2 + i * step, random.expovariate(6) * size] for i in range(1000)]
        for lv in bids[180:184]: lv[1] += 0.9 * size * (3 if name == 'kraken' else 1)          # a wall ~0.35% below
        for lv in asks[300:303]: lv[1] += 0.8 * size
        return {'bids': bids, 'asks': asks}
    f.fetch_order_book = fob
    return f
T.new_exchange = lambda name: make_fake(name)
import mock_coinalyze as MC
# perps for every coin on the mock
for coin, px_, n in (('ETH', 3100, 4), ('SOL', 145, 4), ('ZEC', 520, 3)):
    MC.MKTS = [m for m in MC.MKTS if not (m['base_asset'] == coin)]
    for code in ['A', '6', '3', 'H'][:n]:
        sym = f'{coin}USDT_PERP.{code}'
        MC.MKTS.append({"symbol": sym, "exchange": code, "base_asset": coin, "quote_asset": "USDT", "is_perpetual": True,
                        "margined": "STABLE", "oi_lq_vol_denominated_in": "BASE_ASSET"})
        MC.BASEOI[sym] = 1e9 * px_ / 90000 * 20; MC.VOLBTC[sym] = 50 * 90000 / px_; MC.LIQ[sym] = (300, 150); MC.FUND[sym] = 0.0001
MC.EXCH.append({"name": "Hyperliquid", "code": "H"})
MC.start()
import open_interest as OI; OI.BASE = 'http://127.0.0.1:8899/v1'
import json as _j, threading as _th
def _dump():
    while True:
        time.sleep(5); open(SANDBOX / 'CALLS_LOG.json', 'w').write(_j.dumps([(c[0], c[1], len(c[2].split(',')) if c[2] else 1) for c in MC.CALLS]))
_th.Thread(target=_dump, daemon=True).start()

if "--slow-sol" in FLAGS:                                   # SOL history arrives ~70s late
    T0 = time.time(); _orig = Fake.fetch_ohlcv
    def _slow(self, symbol, timeframe, since=None, limit=300, params={}):
        if symbol == 'SOL/USD' and time.time() - T0 < 70:
            time.sleep(1.0); return []
        return _orig(self, symbol, timeframe, since, limit, params)
    Fake.fetch_ohlcv = _slow
if "--coinbase-limit" in FLAGS:                             # fake Coinbase enforces 10 requests/s per computer
    HITS, LK = collections.deque(), threading.Lock()
    def _gate(self):
        self.throttle(1)
        if self.id != 'coinbase': return
        with LK:
            now = time.time()
            while HITS and HITS[0] < now - 1: HITS.popleft()
            if len(HITS) >= 10: raise ccxt.RateLimitExceeded('coinbase {"message":"Too many requests"}')
            HITS.append(now)
    _o = Fake.fetch_ohlcv
    def _fo(self, *a, **k): _gate(self); return _o(self, *a, **k)
    Fake.fetch_ohlcv = _fo
    _mk = make_fake
    def _mk2(name):
        f = _mk(name); f.enableRateLimit = True; fob = f.fetch_order_book
        f.fetch_order_book = lambda symbol, limit=None, params={}, _f=f: (_gate(_f), fob(symbol, limit, params))[1]
        return f
    T.new_exchange = lambda name: T.fc.pace(_mk2(name))
sys.argv = ['x', '--no-browser']
T.main()
