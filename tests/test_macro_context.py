"""macro_context.py (DeFiLlama + Polymarket context), tested fully offline: urlopen is replaced by a fake, so no
request ever leaves the computer. Checks the 1-hour cache, the 5-minute per-site cooldown after an error (fail open:
None or the last good answer, never an exception), and the snapshot's shape for SOL and BTC.

    python tests/test_macro_context.py          (also run by tests/run_all.py)
"""
import io
import json
import sys
import unittest
import urllib.error
from unittest.mock import patch

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _setup  # noqa: F401,E402  (puts the repo root on the import path)
import macro_context as mc

CHAINS = [{"name": "Ethereum", "tvl": 61_000_000_000.0, "tokenSymbol": "ETH"},
          {"name": "Solana", "tvl": 9_500_000_000.0, "tokenSymbol": "SOL"},
          {"name": "Tron", "tvl": 7_000_000_000.0, "tokenSymbol": "TRX"}]
MARKETS = [{"question": f"Will it happen #{k}?", "outcomePrices": "[\"0.6\", \"0.4\"]", "volume": "12345.6",
            "endDate": "2026-12-31T00:00:00Z"} for k in range(5)]


class FakeResp:
    def __init__(self, body, status=200):
        self.status, self.headers, self._b = status, {}, json.dumps(body).encode()
    def read(self): return self._b
    def __enter__(self): return self
    def __exit__(self, *a): return False


def fake_urlopen(calls, fail_hosts=()):
    def opener(req, timeout=None):
        url = req.full_url
        calls.append(url)
        if any(h in url for h in fail_hosts):
            raise urllib.error.URLError("network down")
        if "llama.fi" in url:
            return FakeResp(CHAINS)
        if "polymarket" in url:
            return FakeResp(MARKETS)
        raise AssertionError(f"unexpected URL {url}")
    return opener


class MacroContextTests(unittest.TestCase):
    def setUp(self):
        mc._CACHE.clear()
        mc._COOLDOWN_UNTIL.clear()

    # 1. cache
    def test_cache_prevents_duplicate_calls(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls)):
            a = mc.get_chain_tvl("ETH")
            b = mc.get_chain_tvl("eth")
            c = mc.get_chain_tvl("SOL")          # same /v2/chains answer serves SOL too
        self.assertEqual(a, {"chain": "Ethereum", "tvl_usd": 61_000_000_000.0, "token_symbol": "ETH"})
        self.assertEqual(a, b)
        self.assertEqual(c["chain"], "Solana")
        self.assertEqual(len(calls), 1, calls)

    def test_cache_expires_after_ttl(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls)), \
             patch.object(mc.time, "monotonic", side_effect=[1000.0, 1000.0, 1000.0 + 3601, 1000.0 + 3601]):
            mc.get_chain_tvl("ETH")
            mc.get_chain_tvl("ETH")
        self.assertEqual(len(calls), 2, calls)

    def test_coin_without_chain_makes_no_request(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls)):
            self.assertIsNone(mc.get_chain_tvl("BTC"))
            self.assertIsNone(mc.get_chain_tvl("ZEC"))
        self.assertEqual(calls, [])

    # 2. errors: cooldown + fail open
    def test_error_fails_open_and_starts_cooldown(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls, fail_hosts=("llama.fi",))):
            self.assertIsNone(mc.get_chain_tvl("ETH"))          # no exception, just None
            self.assertIsNone(mc.get_chain_tvl("SOL"))          # host cooling down: not asked again
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("api.llama.fi", mc._COOLDOWN_UNTIL)
        self.assertGreater(mc._COOLDOWN_UNTIL["api.llama.fi"], mc.time.monotonic() + mc.ERROR_COOLDOWN - 5)

    def test_cooldown_is_per_host(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls, fail_hosts=("llama.fi",))):
            mc.get_chain_tvl("ETH")
            odds = mc.get_polymarket_odds("Bitcoin", limit=3)
        self.assertEqual(len(odds), 3)                          # Polymarket still answered
        self.assertTrue(any("polymarket" in u for u in calls))

    def test_http_error_and_bad_json_fail_open(self):
        def http_500(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 500, "server error", {}, io.BytesIO(b""))
        with patch.object(mc.urllib.request, "urlopen", side_effect=http_500):
            self.assertIsNone(mc.get_polymarket_odds("Solana"))
        mc._COOLDOWN_UNTIL.clear()

        class NotJson(FakeResp):
            def read(self): return b"<html>busy</html>"
        with patch.object(mc.urllib.request, "urlopen", return_value=NotJson(None)):
            self.assertIsNone(mc.get_chain_tvl("SOL"))
        mc._COOLDOWN_UNTIL.clear()
        with patch.object(mc.urllib.request, "urlopen", return_value=FakeResp(CHAINS, status=503)):
            self.assertIsNone(mc.get_chain_tvl("SOL"))

    def test_error_after_cache_expiry_returns_last_good_answer(self):
        calls = []
        ok = fake_urlopen(calls)
        with patch.object(mc.urllib.request, "urlopen", side_effect=ok):
            first = mc.get_chain_tvl("ETH")
        url = "https://api.llama.fi/v2/chains"
        mc._CACHE[url] = (0.0, mc._CACHE[url][1])               # expire it
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls, fail_hosts=("llama.fi",))):
            again = mc.get_chain_tvl("ETH")
        self.assertEqual(first, again)

    # 3. snapshot shape
    def test_snapshot_sol(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls)):
            snap = mc.get_macro_snapshot(" sol ")
        self.assertEqual(set(snap), {"coin", "chain_tvl", "polymarket"})
        self.assertEqual(snap["coin"], "SOL")
        self.assertEqual(snap["chain_tvl"]["chain"], "Solana")
        self.assertEqual(len(snap["polymarket"]), 3)
        self.assertEqual(set(snap["polymarket"][0]), {"question", "outcome_prices", "volume_usd", "end_date"})
        self.assertTrue(any("Solana" in u and "limit=3" in u for u in calls), calls)

    def test_snapshot_btc(self):
        calls = []
        with patch.object(mc.urllib.request, "urlopen", side_effect=fake_urlopen(calls)):
            snap = mc.get_macro_snapshot("BTC")
        self.assertEqual(set(snap), {"coin", "chain_tvl", "polymarket"})
        self.assertEqual(snap["coin"], "BTC")
        self.assertIsNone(snap["chain_tvl"])                    # Bitcoin has no DeFiLlama chain entry here
        self.assertEqual(len(snap["polymarket"]), 3)
        self.assertFalse(any("llama.fi" in u for u in calls))

    def test_snapshot_all_offline_never_raises(self):
        with patch.object(mc.urllib.request, "urlopen", side_effect=OSError("no internet")):
            snap = mc.get_macro_snapshot("ETH")
        self.assertEqual(snap, {"coin": "ETH", "chain_tvl": None, "polymarket": None})

    def test_blank_keyword(self):
        with patch.object(mc.urllib.request, "urlopen", side_effect=AssertionError("should not be called")):
            self.assertIsNone(mc.get_polymarket_odds("   "))


if __name__ == "__main__":
    res = unittest.main(exit=False, verbosity=1).result
    n = res.testsRun
    bad = len(res.failures) + len(res.errors)
    print(f"\n{n - bad}/{n} passed")                 # the line tests/run_all.py reads
    sys.exit(1 if bad else 0)
